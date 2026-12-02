# rentalkit

A Python toolkit for short-term rental hosts. Airbnb gives individual hosts no API, so
rentalkit talks to a channel manager that is an approved Airbnb software partner and
puts the same commands on top of whichever one you use:

| Backend | Status |
|---------|--------|
| Beds24 (API V2) | Built against the published OpenAPI spec. **Not live-tested.** |
| Hospitable (Public API v2) | Built from reported field names. **Not live-tested, not verified against the official reference.** |
| Smoobu | Request signing follows the vendor docs; endpoint shapes partly from a summary. **Not live-tested.** |

One backend is active at a time, chosen in the config file. Switching needs only a
config change and new credentials: everything stored locally is keyed on the Airbnb
confirmation code, so messages, documents and reports survive the switch.

What it does:

- **Reservations**: sync and list.
- **Monthly guest report**: bookings, arrivals, nights, guest-nights, occupancy, optionally by guest country.
- **Prices from CSV**: diff against the live calendar, write on confirmation, verify, audit.
- **Messages**: sync threads, inbox, reply with free text or a template.
- **Guest documents**: every attachment guests send (typically ID photos) is saved encrypted on local disk.
- **Invoices**: per-booking financial lines exported as CSV or JSON.
- A **CLI** and an optional **web interface** over the same code.

Nothing remote is ever changed by default. Price writes need `--apply` and a typed
confirmation; messages need `--send`; the web pages always show a preview first.

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync                 # CLI + web interface + test tools
uv run rentalkit --help
uv run pytest           # all HTTP is mocked
uv run ruff check
```

## Configure

```sh
uv run rentalkit config init     # writes ~/.config/rentalkit/config.toml
uv run rentalkit config show
```

`RENTALKIT_CONFIG` overrides the path. The file holds no secrets.

```toml
backend = "beds24"            # beds24 | hospitable | smoobu
property_timezone = "UTC"     # IANA name of the property's timezone
currency = "EUR"
docs_dir = "~/RentalDocs"     # encrypted guest documents; keep it off cloud-synced folders
db_path = "~/.local/share/rentalkit/rentalkit.db"
retention_days = 0            # 0 = never purge documents automatically

[prices]
min_price = 50                # guard rails for the price CSV
max_price = 500

[beds24]
property_id = 0
room_id = 0
price_slot = "price1"         # the slot the Airbnb connection reads

[hospitable]
property_uuid = ""

[smoobu]
apartment_id = 0
```

Stay dates and "today" always use `property_timezone`, never the clock of the machine
running the tool.

### Credentials

```sh
uv run rentalkit auth setup [--backend NAME]   # hidden prompts, then lists your units
uv run rentalkit auth status                   # validity, scopes, rate-limit budget
uv run rentalkit backend info                  # capability table of the active backend
```

`auth setup` prints the unit ids to copy into the config file. Credentials go to the OS
keychain (through `keyring`) and nowhere else. Never paste them into files or chats.

| Backend | What to create first |
|---------|----------------------|
| Beds24 | A daily price on the room connected to Airbnb, then an **invite code** (Settings > Marketplace > API, valid 24 hours) with scopes `all:bookings`, `all:bookings-personal`, `all:bookings-financial`, `all:inventory`, `read:properties`. Refresh tokens expire after 30 days unused, so run a sync at least monthly. |
| Hospitable | A paid plan and a **Personal Access Token** with read and write (Apps > API access > Access tokens). |
| Smoobu | A paid plan and an **API key and secret** (Settings > For Developers) with access to guest personal data allowed. Keys unused for 90 days are switched off. |

## Commands

### Reservations

```sh
rentalkit reservations sync [--from 2026-01-01 --to 2027-12-31]   # default: 12 months each way
rentalkit reservations list [--from --to] [--status confirmed] [--all] [--csv]
rentalkit reservations upcoming
```

`list` shows confirmed reservations and requests; `--all` adds cancelled and blocked.

### Monthly guest report

```sh
rentalkit report monthly --year 2026 [--by-country] [--csv]
```

Confirmed reservations only. `bookings` and `arrivals` go to the month of the arrival
date. `nights` and `guest_nights` are split night by night, so a stay across two months
(or two years) is divided; the departure day is not a night. `occupancy_pct` is nights
over days in the month. **Guests are adults plus children; infants are not counted.**
`--by-country` adds arrivals and guest-nights per country with an `unknown` bucket. The
report reads the local cache, so it works across a backend switch.

### Prices from CSV

```sh
rentalkit prices show --from 2027-01-01 --to 2027-01-31
rentalkit prices push prices.csv            # dry run: prints the diff
rentalkit prices push prices.csv --apply    # asks you to type "apply", writes, verifies
```

```csv
start_date,end_date,price,min_stay
2026-12-20,2027-01-06,180,4
2027-01-07,2027-01-31,120,2
2027-02-01,2027-03-15,150,
```

- ISO dates; `end_date` is **inclusive** (the last night at that price).
- `price` per night with a decimal point. `min_stay` is optional; empty leaves it unchanged.
- Gaps between ranges mean "do not touch".
- All problems are reported together with line numbers: bad dates, `start > end`, overlaps, dates in the past, prices outside the guard rails, min stay outside 1 to 30.
- A range that covers nights already reserved gives a warning, not an error.
- After writing, the calendar is read again, every date is checked, and an audit record (time, backend, CSV hash, before, after) is stored in SQLite.

### Messages

```sh
rentalkit messages sync [--days 60]        # arrivals within 60 days either way; then downloads attachments
rentalkit messages inbox [--unread]
rentalkit messages show HMXXXXXXXX          # backend id or Airbnb confirmation code
rentalkit messages templates
rentalkit messages send HMXXXXXXXX --template welcome_en          # preview only
rentalkit messages send HMXXXXXXXX --text "See you at 15:00" --send
rentalkit messages mark-read HMXXXXXXXX
```

Templates are Jinja2 plain-text files named `<name>.txt.j2`. Your own go in
`~/.config/rentalkit/templates/` and override the packaged ones (`welcome_en`,
`id_request_en`, `checkout_en`). Variables: `guest_first_name`, `guest_name`, `arrival`,
`departure`, `nights`, `guests`, `adults`, `children`, `code`; filter
`{{ arrival | datefmt("%d/%m/%Y") }}`. An unknown variable is an error, not a blank.
Where the backend cannot mark messages read, the read state is kept locally.

### Guest documents

```sh
rentalkit docs sync [--retry-missed]
rentalkit docs list [--reservation HMXXXXXXXX]
rentalkit docs open 12                       # decrypts to a temp file, removes it afterwards
rentalkit docs purge --older-than 90         # dry run
rentalkit docs purge --older-than 90 --apply
```

Files are stored as
`<docs_dir>/<arrival YYYY-MM>/<airbnb_code>_<lastname>/<message_id>_<n>.<ext>.enc`.
The type comes from the file content, the same content is never stored twice, and an
attachment whose link had already expired is recorded as `missed` and reported on every
run. See [Security and privacy](#security-and-privacy).

### Invoices

```sh
rentalkit invoices export --from 2026-01-01 --to 2026-12-31 [--by departure] [--out invoices.csv] [--json]
```

One row per invoice line (`accommodation`, `cleaning`, `host_fee`, `tax`, `payout`,
`other`), then a `total` row per reservation. The total leaves the payout line out.

### Everything at once

```sh
rentalkit sync --all [--days 30]
```

Reservations, messages, documents, and the retention purge when `retention_days > 0`.
It prints counts and ids only, so its log holds no guest data.

## Web interface

```sh
uv run rentalkit web set-password                    # at least 10 characters
uv run rentalkit web serve                           # http://127.0.0.1:8765
uv run rentalkit web serve --host 0.0.0.0 --sync-every 20
```

FastAPI with server-rendered pages: overview, reservations, messages (preview, then
send), report, prices (upload CSV, diff, typed confirmation), documents, invoice export,
backend status. There is no JavaScript and no external asset. One password, a signed
session cookie, a CSRF token on every form, a strict content security policy, and
lockout after five wrong passwords. Credentials for the channel manager are never
entered in the browser, only with `rentalkit auth setup`.

It speaks plain HTTP, so use it on localhost, on your home network or over a private
VPN such as Tailscale. **Do not expose it to the internet.**

## Running it on an always-on machine

Attachment links can be short-lived (Beds24's documentation says Airbnb keeps an
attachment for about an hour), so the sync should run every 20 minutes on a machine that
does not sleep. Whether an old attachment can be fetched again later is not yet known
(see [spikes](#before-trusting-it-the-spikes)); until it is, assume it cannot.

### Docker, on a home server or NAS

One container runs the web interface and the 20-minute sync.

```sh
cd deploy/nas
mkdir data && cp config.toml.example data/config.toml     # then edit it
openssl rand -base64 32 > master.key && chmod 600 master.key
export PUID=$(id -u) PGID=$(id -g)                        # owner of ./data and master.key
docker compose up -d --build

docker compose exec rentalkit rentalkit auth setup         # channel-manager credentials
docker compose exec rentalkit rentalkit web set-password
docker compose logs -f
```

Then open `http://<host>:8765`. If Docker Hub is not reachable, set
`PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim` before building.

A container has no OS keychain, so there the credentials live in `data/secrets.enc`,
encrypted with a key derived from `master.key` (mounted as a Docker secret). The file
alone is useless, but anyone with administrator access to the host can read both, so:

- keep the host patched and free of unknown software before guest documents live on it;
- reach it only from the local network or a private VPN, with no port forwarding;
- back up `data/` **and** `master.key`; without the key the documents cannot be decrypted.

The container runs as a non-root user with a read-only filesystem and no capabilities.

### macOS (launchd) or cron

`scheduling/com.rentalkit.sync.plist` and `scheduling/crontab.example` run
`rentalkit sync --all` every 20 minutes. A laptop does not run the job while it sleeps.

### Rate limits

A full sync is one reservation call plus one message call per booking arriving within
30 days either way. Beds24 allows 100 credits per 5 minutes and does not publish the
cost per call, Smoobu allows 700 requests per minute, Hospitable does not publish its
limit. The client reads the rate-limit headers and waits on HTTP 429. Check the real
cost with spike S5 before relying on the 20-minute schedule.

## Capability matrix

From documentation only; update it after the spikes. `rentalkit backend info` prints the
live version with notes.

| Capability | Beds24 | Hospitable | Smoobu |
|------------|--------|------------|--------|
| Read reservations | Yes | Yes | Yes |
| Read calendar prices | Yes | Yes | Yes |
| Write prices | Yes | Yes (cents, unverified) | Yes |
| Write min stay | Yes | No (unverified, disabled) | Yes |
| Read messages | Yes | Yes | Yes |
| Send text message | Yes (OTA bookings only) | Yes (throttled to 1 per 31 s per booking) | Yes |
| Mark message read | Yes | No (kept locally) | No (kept locally) |
| Guest attachments | Yes in the API spec, inline on the message; **not live-verified** | Reported as a list of links; **not verified** | Not documented; treated as unsupported |
| Invoice / financial data | Yes (invoice items on the booking) | Yes (financials on the reservation) | Partial (price elements) |
| Guest country | Yes | No | No |

A feature the active backend cannot do fails with a clear
"`<feature>`: not supported by `<backend>`" message.

## Before trusting it: the spikes

The adapters were written from documentation. These checks against a real account
decide whether the mapping is right, and S1 can decide which backend to use at all.

```sh
uv run python spikes/spike.py s1 --reservation <id or code>   # are attachments reachable?
uv run python spikes/spike.py s2 --reservation <id or code>   # reservation fields
uv run python spikes/spike.py s3 --reservation <id or code>   # financial data
uv run python spikes/spike.py s4                               # calendar read
uv run python spikes/spike.py s4 --write-test                  # one date ~11 months ahead, asks first, restores
uv run python spikes/spike.py s5                               # rate-limit headers per call
uv run pytest --live                                           # read-only smoke tests
```

Raw responses go to `spikes/<backend>/out/` (git-ignored, long strings cut so no ID
photo is written unencrypted). Known open points:

- **Beds24**: which field holds the Airbnb confirmation code (`apiReference` is assumed); whether attachment content really arrives and for how long; whether the calendar `to` date is inclusive; the expected Airbnb payout needs Channel Manager > Airbnb > Invoice enabled.
- **Hospitable**: every field name; whether amounts are in cents; the calendar write method; whether attachment links need the token.
- **Smoobu**: the meaning of the `from`/`to` filters; message timestamps; whether an attachment field exists; the `/api/rates` shapes.

## Switching backend

1. Connect the listing to the new channel manager.
2. `rentalkit auth setup --backend <new>` and copy the unit id into its config section.
3. Set `backend = "<new>"` in the config file.
4. `rentalkit sync --all`.

Old reservations, threads and documents stay; reports count each Airbnb booking once.

## Security and privacy

Guest identity documents are sensitive personal data.

- Documents are encrypted at rest (Fernet); the key is in the OS keychain (or the encrypted secrets file in a container). Folders are `0700`, files `0600`. Lose the key and the documents are gone.
- `docs_dir` should sit outside any cloud-synced folder; rentalkit warns if it looks like one.
- Retention is yours to decide: `retention_days` and `docs purge`. No legal assumption is built in.
- Logs hold ids only: no message text, guest names, document contents, tokens or secrets. Auth headers are redacted in debug output.
- Documents and message contents are never sent to any third-party service.
- Message text and guest names are stored unencrypted in the SQLite cache (file mode `0600`).
- `.gitignore` covers the database, spike output and CSV exports. Test fixtures are synthetic; never commit a real API response.

## Layout

```
src/rentalkit/
  cli.py            typer app, thin
  config.py         settings, paths, guard rails, backend selection
  secrets.py        OS keychain, or encrypted file for containers
  models.py         Reservation, Message, Attachment, InvoiceLine, PriceRange, CalendarDay
  store.py          SQLite cache + audit log
  backends/         base.py (protocol, capabilities), factory.py, http.py, beds24.py, hospitable.py, smoobu.py
  services/         reservations, reports, prices, messages, documents, invoices, sync
  templates/        message templates
  web/              FastAPI app, pages, stylesheet
tests/
  contract/         one suite run against all three adapters, HTTP mocked
  unit/             services, store, CLI, web
  live/             read-only smoke tests (--live)
  fixtures/         synthetic JSON only
spikes/             verification scripts
deploy/nas/         docker compose for an always-on host
scheduling/         launchd plist, cron line
```

Only `backends/` knows a platform's JSON. Money is `Decimal` everywhere; adapters convert
to whatever the platform uses.
