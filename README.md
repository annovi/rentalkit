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
- **Guest register**: passports, ID cards and driving licences are read on your own machine and proposed as guests for you to check.
- **Export files**: files for a statistics office or a guest registration portal, described by small profile files you write once.
- **Knowledge base**: the questions guests asked before and what you answered, searchable.
- **Reply assistant**: suggests a reply from a model on your own machine or from Claude. It only ever drafts: you read, edit and send.
- **Invoices**: per-booking financial lines exported as CSV or JSON.
- A **CLI** and a **web interface** over the same code, on a laptop or in one Docker container.

Nothing remote is ever changed by default. Price writes need `--apply` and a typed
confirmation; messages need `--send`; the web pages always show a preview first; export
files are written for you to upload yourself.

Contents: [First evening](#first-evening-from-nothing-to-a-working-setup) ·
[Routine](#routine) · [Configure](#configure) · [Commands](#commands) ·
[Web interface](#web-interface) · [Always-on machine](#running-it-on-an-always-on-machine) ·
[Capability matrix](#capability-matrix) · [Spikes](#before-trusting-it-the-spikes) ·
[Extending](#extending-it) · [Security and privacy](#security-and-privacy) · [Layout](#layout)

## First evening: from nothing to a working setup

Do these in order. Every step is explained further down.

1. **Get the code and the tools.** Python 3.12+ and [uv](https://docs.astral.sh/uv/).

   ```sh
   git clone <the address of this repository> rentalkit && cd rentalkit
   uv sync                    # CLI, web interface, document reader, assistant, test tools
   uv run pytest              # everything is mocked: no account needed
   uv run rentalkit --help
   ```

2. **Install the document reader** (optional, only for the guest register).

   ```sh
   brew install tesseract                  # macOS. Debian/Ubuntu: sudo apt install tesseract-ocr
   uv run rentalkit guests setup-reader    # once: the model for passports and ID cards (11 MB)
   ```

3. **Write the config file** and edit it: backend, timezone of the property, country.

   ```sh
   uv run rentalkit config init            # writes ~/.config/rentalkit/config.toml
   uv run rentalkit config show
   ```

4. **Connect the channel manager.** Create the credential in its web site first (see
   [Credentials](#credentials)), then:

   ```sh
   uv run rentalkit auth setup             # hidden prompts; prints your unit ids
   ```

   Copy the unit id it prints into the backend's section of the config file, then
   `uv run rentalkit auth status`.

5. **Check that the adapter matches your account.** The adapters were written from
   documentation and have never seen a real account. Run the
   [spikes](#before-trusting-it-the-spikes) (read-only) and compare what they print with
   what you see in the channel manager. Do this before relying on anything.

6. **First sync**, then look around:

   ```sh
   uv run rentalkit sync --all
   uv run rentalkit reservations upcoming
   uv run rentalkit messages inbox
   uv run rentalkit docs list
   ```

7. **Start the web interface.**

   ```sh
   uv run rentalkit web set-password       # at least 10 characters
   uv run rentalkit web serve              # http://127.0.0.1:8765
   ```

8. **Optional extras**, each on its own: [export profiles](#export-files),
   [knowledge base](#knowledge-base) (`rentalkit kb build --history 365`),
   [reply assistant](#reply-assistant).

9. **Keep it running.** Attachment links can expire within the hour, so the sync should
   run every 20 minutes on a machine that does not sleep: see
   [Running it on an always-on machine](#running-it-on-an-always-on-machine).

## Routine

| When | What | Where |
|------|------|-------|
| Every 20 minutes, by itself | Reservations, messages, documents, reading new documents | `rentalkit sync --all`, or the container |
| When a guest writes | Read, look at similar past answers, optionally ask for a draft, preview, send | Web: *Messages* |
| Before each arrival | Check the guests read from the documents, add what is missing, mark as checked | Web: *Guests* |
| When a registration is due | Write the per-guest file for the arrival day, upload it yourself, delete it | Web: *Exports* |
| Once a month | Statistics file for the month, upload it yourself; monthly report | Web: *Exports*, *Report* |
| When prices change | Edit the CSV, dry run, apply | `rentalkit prices push` |
| Now and then | `rentalkit auth status`; back up the data folder and the key; purge old documents | |

## Configure

```sh
uv run rentalkit config init     # writes ~/.config/rentalkit/config.toml
uv run rentalkit config show
```

`RENTALKIT_CONFIG` overrides the path. The file holds no secrets.

```toml
backend = "beds24"            # beds24 | hospitable | smoobu
property_timezone = "UTC"     # IANA name of the property's timezone, e.g. Europe/Paris
currency = "EUR"
docs_dir = "~/RentalDocs"     # encrypted guest documents; keep it off cloud-synced folders
db_path = "~/.local/share/rentalkit/rentalkit.db"
retention_days = 0            # 0 = never purge documents and guest data automatically
home_country = ""             # the property's country (ISO code, e.g. FR): guests from it
                              # are counted by residence region in statistics exports
exports_dir = "~/.config/rentalkit/exports"   # export profiles and their code tables

[assistant]
provider = "off"              # off | local | anthropic
model = ""                    # local: a model of your server; anthropic: empty = default
base_url = "http://127.0.0.1:11434/v1"   # the local model server (Ollama's default address)
# house_info = "~/.config/rentalkit/house_info.md"   # facts the assistant may use
# language = ""               # reply language; empty = the language the guest wrote in
# examples = 4                # past answers shown to the model (0 to 10)
# embeddings_model = ""       # a local embeddings model, for search by meaning
# effort = "low"              # Claude only: low | medium | high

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
running the tool. Other paths you can set: `templates_dir` (message templates),
`ocr_data_dir` (the document reader's model), `ocr_language` (default `eng`).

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

A paid plan gives you the credential, not a verified adapter: run the
[spikes](#before-trusting-it-the-spikes) first, and expect to adjust field names in the
adapter of the backend you choose.

## Commands

Every command accepts a reservation as the backend's id or as the Airbnb confirmation
code (`HMXXXXXXXX`). Run them with `uv run rentalkit ...`.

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
rentalkit messages show HMXXXXXXXX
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
Where the backend cannot mark messages read, the read state is kept locally. A text that
still holds a `[TO CHECK: ...]` note from the reply assistant is refused until you
replace the note.

### Guest documents

```sh
rentalkit docs sync [--retry-missed]
rentalkit docs list [--reservation HMXXXXXXXX]
rentalkit docs open 12                       # decrypts to a temp file, removes it afterwards
rentalkit docs add HMXXXXXXXX passport.jpg id-back.pdf   # a file that came another way
rentalkit docs purge --older-than 90         # dry run
rentalkit docs purge --older-than 90 --apply
```

Files are stored as
`<docs_dir>/<arrival YYYY-MM>/<airbnb_code>_<lastname>/<message_id>_<n>.<ext>.enc`.
The type comes from the file content, the same content is never stored twice, and an
attachment whose link had already expired is recorded as `missed` and reported on every
run. `docs add` (web: *Guests* > a reservation > Upload) is the way in when the backend
does not deliver attachments or a guest sends the document by mail. `purge` counts the
days from the end of the stay. See [Security and privacy](#security-and-privacy).

### Guest register

Who stays: one record per guest, read from the stored documents or typed in. Records are
encrypted with the key that protects the documents.

```sh
brew install tesseract                   # once (Debian/Ubuntu: apt install tesseract-ocr)
rentalkit guests setup-reader            # once: model for passports and ID cards, checksum verified

rentalkit guests scan [--reservation HMXXXXXXXX] [--rescan]   # read stored documents now
rentalkit guests list [--month 2027-03]  # per stay: booked, registered, to review, origins, to do
rentalkit guests show HMXXXXXXXX         # prints personal data on your terminal
rentalkit guests add HMXXXXXXXX --surname Example --given-names Ada --sex F \
    --birth-date 1985-05-05 --birth-country FR --birth-place Springfield --nationality FR \
    --document-type passport --document-number C01X00T47 --document-country FR
rentalkit guests add HMXXXXXXXX --nationality DE --count 2    # a head count is enough for statistics
rentalkit guests edit HMXXXXXXXX 3 --birth-country US --region N1   # saving marks it as checked
rentalkit guests lead HMXXXXXXXX 3       # make guest 3 the lead guest
rentalkit guests remove HMXXXXXXXX 4     # a duplicate, a wrong reading
rentalkit guests confirm HMXXXXXXXX      # "I checked them all against the documents"
rentalkit guests purge [--older-than 90] [--apply]   # erase personal data, keep the origin
```

The scheduled sync reads every new document once. Reading happens on your machine with
the local `tesseract` program: no image and no text leaves it, and no decrypted copy is
written to disk.

What is understood:

- **Passports and ID cards**: the machine-readable zone (two or three lines of capitals
  and `<`), with its check digits. Gives surname, given names, sex, birth date,
  nationality, document type, number, issuing state and expiry.
- **Driving licences in the EU format**: the numbered fields (1 surname, 2 given names,
  3 date and place of birth, 4b expiry, 5 number).
- **A labelled place of birth** printed on the document.
- **Files**: JPEG, PNG, WebP, HEIC and AVIF photos, TIFF, BMP, and the first three pages
  of a PDF. A **screenshot of a digital ID** (a wallet app, a digital driving licence)
  is read like a photo, as long as it shows one of the three things above.

What is not:

- QR codes and wallet credentials are not decoded and nothing is verified
  cryptographically. A screenshot is evidence of what the guest showed, not proof.
- The **country of birth** is not in a machine-readable zone, and the **place of birth**
  only where the document prints it with a label: expect to type them. A driving licence
  gives no sex and no nationality.
- Twins (same birth date in one booking) are taken for one person: add the second by hand.

Every reading is a **proposal**. It shows as "to review" until you compare it with the
picture and mark it as checked (web: *Save as checked* or *mark as checked*; CLI:
`guests edit` or `guests confirm`). Per-guest export files leave a stay out until every
guest is registered and checked.

Origins, for statistics: a guest counts under the nationality; a guest from
`home_country` counts under the residence region you type (`--region`). When nobody is
registered for a stay, the booking's country is used for everybody and the count is
shown as assumed.

### Export files

Authorities ask for files in their own formats: a statistics office wants arrivals by
origin, a registration portal wants one line per guest. rentalkit has no such format
built in. A **profile**, a small TOML file in `exports_dir`, describes one; code tables
are CSV files next to it. Nothing is sent: the file is written for you to upload.

```sh
mkdir -p ~/.config/rentalkit/exports
cp docs/examples/exports/* ~/.config/rentalkit/exports/      # two examples with invented codes

rentalkit export list
rentalkit export run statistics-example --month 2027-03      # one record per origin group
rentalkit export run register-example --date 2027-03-10      # one line per guest of that day
rentalkit export run register-example --reservation HMXXXXXXXX [--group]
rentalkit export run statistics-example --month 2027-03 --replace     # a correction
```

A reservation whose data is incomplete is named with the reason and no file is written,
unless you pass `--partial`. A per-guest file holds personal data: it is written
readable by you only; delete it once it is uploaded.

The two examples under [`docs/examples/exports`](docs/examples/exports) are the
reference: copy one, rename it, and change field names, widths, date formats and codes
to what your authority publishes. A profile in short:

```toml
description = "Arrivals by origin"
records = "origin"            # origin: one record per group of guests with the same origin
                              # guest:  one record per guest (personal data)
format = "json"               # json | csv | fixed (fixed-width text)
period = "month"              # what one file usually covers: month | day
home_country = "FR"           # optional: the country this profile is for (else the config's)
filename = "arrivals_{period}.json"
numbers_as_text = true        # json: "2" instead of 2
replace_fields = ["property", "arrival"]   # json: what a correction record carries

[values]
property_code = "EXAMPLE-0001"             # constants you can use as values

[[fields]]
name = "origin"               # the name in the file (json key, csv header)
value = "origin"              # which value: see the list below
map = { XKX = "KOS" }         # translate some values, keep the others
table = "origins"             # then look the result up in a code table (refuses unknown ones)

[tables.origins]
file = "origins-example.csv"
keys = ["{code}"]             # what a value may be looked up by; case and accents are ignored
value = "code"                # the column that is written
```

- **Values.** Always: `arrival`, `departure`, `nights`, `reservation`, and your `[values]`.
  With `records = "origin"`: `origin`, `origin_country`, `origin_region`, `persons`. With
  `records = "guest"`: `role` (`single`, `family_head`, `family_member`, `group_head`,
  `group_member`), `surname`, `given_names`, `sex`, `birth_date`, `birth_country`,
  `birth_place`, `nationality`, `residence_region`, `document_type`, `document_number`,
  `document_country`, `document_place`, `document_expiry`.
- **Field options.** `text` (a fixed text instead of `value`), `fallback` (another value,
  used when `value` is empty), `width`, `date_format`, `map`, `table`, `column` (write
  another column of the table), `optional`, `upper`, `ascii` (drop accents), `truncate`,
  `max`, `zero_pad`, and `when` with `else`.
- **Conditions** for `when`: `domestic` / `foreign` (nationality against the home
  country), `domestic_birth` / `foreign_birth`, `domestic_document` /
  `foreign_document`, `lead` / `member`. `else = { text = " ", width = 6 }` says what to
  write otherwise.
- **File options.** `encoding`, `line_ending`, `final_line_ending`, `delimiter` and
  `header` (csv), `require_confirmed` (per-guest files; default true).
- **Tables.** `delimiter`, `encoding`, several `keys` patterns such as
  `["{name}", "{name} {district}"]`, and `prefer_empty = "valid_until"` to prefer the row
  that is still valid. A value that matches several rows is refused with "write it more
  precisely".

A wrong profile is refused with the reason when it is loaded. Check a new one against
made-up guests before you use it for real, and keep profiles that say where your
property is out of public places.

### Knowledge base

Guests ask the same questions. Every guest message that got a reply from you becomes a
question/answer pair, built on your machine from the threads already stored.

```sh
rentalkit kb build --history 365     # first fetch the threads of stays of the last year (text only)
rentalkit kb build                   # count what is stored; with an embeddings model, index the new answers
rentalkit kb search "is there parking nearby?" [--limit 5]
rentalkit kb topics [--min-count 2] [--limit 15]      # what is asked most, with your latest answer
rentalkit kb topics --out faq-draft.md                # a starting point for house_info.md
```

How far back `--history` reaches depends on what the channel manager still holds.
Attachments of past stays are not downloaded.

Matching works two ways:

- **By keywords**, always, with nothing to install. It looks at the sentences that ask
  something, weighs rare words more than common ones, and accepts words that begin alike
  or contain each other ("parking" finds "park", "Garage" finds "Tiefgarage"). It cannot
  know that "car" and "vehicle" mean the same, and it does not cross languages.
- **By meaning**, when you set `embeddings_model` under `[assistant]` to an embeddings
  model of your local server (for example `bge-m3` with Ollama: `ollama pull bge-m3`) and
  run `rentalkit kb build`. This works across wording and languages. The vectors are
  computed and stored locally; run the command again now and then, so that new answers
  are covered too (until then they are found by keywords).

On a message thread the web interface shows the most similar past questions with your
answers and a button to put an answer into the reply box. This help appears while the
guest is waiting for an answer.

### Reply assistant

Suggests a reply to the guest's latest message. **It never sends anything.** A
suggestion lands in the reply box (web) or on the terminal (CLI); you read it, change
it, preview it and send it yourself, exactly like a message you typed.

```toml
[assistant]
provider = "local"            # a model on your own machine or network
model = "llama3.1"            # a model your server has
base_url = "http://127.0.0.1:11434/v1"
```

```sh
rentalkit assistant status [--check]   # what is configured, and where conversation text would go
rentalkit assistant draft HMXXXXXXXX   # prints a draft; sends nothing
```

Providers:

| `provider` | What it is | Where the conversation text goes |
|------------|------------|----------------------------------|
| `off` (default) | No assistant. | Nowhere. |
| `local` | Any server with an OpenAI-compatible API on your machine or network: Ollama, LM Studio, llama.cpp. | To that server only. |
| `anthropic` | Claude through the Anthropic API. Needs a key: `rentalkit assistant setup` (stored in the keychain, never in a file). | To Anthropic: the latest messages of that conversation, the house information and the past answers used as examples. |

Whichever provider: guest documents and the guest register are **never** sent to a
model, and prompts and drafts are never logged.

What makes the drafts useful:

- **House information.** Write the facts in `~/.config/rentalkit/house_info.md`:
  check-in and check-out times, how to get in, parking, Wi-Fi, heating, rubbish, house
  rules, what you never do. The model may use only what is written there, the booking
  dates and head count, and your earlier answers. `rentalkit kb topics --out` gives you
  a draft to start from.
- **Past answers.** The most similar entries of the knowledge base are shown to the
  model as examples of facts and tone.
- **Open points.** Where a fact is missing or the decision is yours (a discount, an
  early check-in, an extra guest), the draft carries a note `[TO CHECK: ...]` instead of
  a guess. A message that still holds such a note cannot be previewed or sent.
- Guest messages are treated as text to answer, never as instructions to the model.

A draft is offered only while the guest is waiting for an answer. With the Claude
provider, `model` empty means the default model; `effort` trades speed for care.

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

Reservations, messages, documents, reading the new documents into the guest register,
and the retention purge when `retention_days > 0`. It prints counts and ids only, so its
log holds no guest data. A document that cannot be read is a note, not an error.

## Web interface

```sh
uv run rentalkit web set-password                    # at least 10 characters
uv run rentalkit web serve                           # http://127.0.0.1:8765
uv run rentalkit web serve --host 0.0.0.0 --sync-every 20
```

FastAPI with server-rendered pages:

| Page | What you do there |
|------|-------------------|
| Overview | Stays in house, next arrivals with their register status, unread threads, missed attachments, last sync, *Sync now*. |
| Reservations | The list, filtered. |
| Messages | Inbox and threads; similar past questions; *Suggest a reply*; preview, then send. |
| Guests | Per month: booked, registered, to review. Per reservation: check, edit, add, upload a document, read again. |
| Exports | Choose a profile and a month or day, check what would be left out, download. |
| Knowledge | Search past questions; the most frequent ones. |
| Report | The monthly report. |
| Prices | Upload a CSV, see the diff, type the confirmation. |
| Documents | The stored documents; view one. |
| Invoices | Export. |
| Backend | Capabilities and credential status. |

There is no JavaScript and no external asset. One password, a signed session cookie, a
CSRF token on every form, a strict content security policy, and lockout after five wrong
passwords. Credentials for the channel manager and the Anthropic key are never entered
in the browser, only with `rentalkit auth setup` and `rentalkit assistant setup`.

It speaks plain HTTP, so use it on localhost, on your home network or over a private
VPN such as Tailscale. **Do not expose it to the internet.**

## Running it on an always-on machine

Attachment links can be short-lived (Beds24's documentation says Airbnb keeps an
attachment for about an hour), so the sync should run every 20 minutes on a machine that
does not sleep. Whether an old attachment can be fetched again later is not yet known
(see [spikes](#before-trusting-it-the-spikes)); until it is, assume it cannot.

### Docker, on a home server or NAS

One container runs the web interface and the 20-minute sync. The image holds the
document reader (`tesseract` and the model for passports and ID cards), so nothing else
has to be installed on the host. It works the same on a laptop with Docker and on a NAS.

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

Everything you own lives in `deploy/nas/data/`, which is `/data` in the container:

| In `data/` | What |
|------------|------|
| `config.toml` | The config file (paths in it are container paths). |
| `rentalkit.db`, `docs/` | The cache and the encrypted documents. |
| `secrets.enc` | Credentials, encrypted with a key derived from `master.key`. |
| `exports/` | Your export profiles and code tables. |
| `templates/` | Your message templates. |
| `house_info.md` | House information for the reply assistant. |

Any command runs inside the container with `docker compose exec rentalkit rentalkit ...`,
for example `... kb build --history 365` or `... assistant setup`. For a local model,
`base_url` must be the address of the machine that runs the model server as seen from
the container, not `127.0.0.1`.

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
"`<feature>`: not supported by `<backend>`" message. Where attachments do not arrive,
documents still get in with `rentalkit docs add` or the upload on the *Guests* page.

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

When a spike shows a different field name, the fix is in one file:
`src/rentalkit/backends/<backend>.py`. Add the real (anonymised, synthetic) shape to
`tests/fixtures/` so the contract tests keep it right.

## Switching backend

1. Connect the listing to the new channel manager.
2. `rentalkit auth setup --backend <new>` and copy the unit id into its config section.
3. Set `backend = "<new>"` in the config file.
4. `rentalkit sync --all`.

Old reservations, threads and documents stay; reports count each Airbnb booking once.

## Extending it

The pieces are separate on purpose:

- **Another channel manager**: one file in `backends/` that implements the protocol in
  `backends/base.py`, one line in `backends/factory.py`, and the contract test suite
  (`tests/contract/`) runs against it unchanged.
- **Another file for an authority**: a profile in `exports_dir`, no code.
- **Another message**: a template file in `templates_dir`.
- **Another model**: any OpenAI-compatible server through `provider = "local"`.
- **A new command or page**: put the logic in `services/` (no printing, no HTTP), then a
  thin command in `cli.py` and a thin route in `web/app.py`. Both front ends call the
  same service, so they cannot drift apart.

`uv run pytest` and `uv run ruff check src/ tests/` must stay green. Fixtures are
synthetic: never commit a real API response, a real guest or a real document.

## Security and privacy

Guest identity documents are sensitive personal data.

- Documents and guest records are encrypted at rest (Fernet); the key is in the OS keychain (or the encrypted secrets file in a container). Folders are `0700`, files `0600`. Lose the key and they are gone.
- `docs_dir` should sit outside any cloud-synced folder; rentalkit warns if it looks like one.
- Documents are read on your own machine. No image, no recognised text and no guest record is sent to any service, including the reply assistant.
- The reply assistant is off by default. With `provider = "local"` conversation text goes to your own model server; with `provider = "anthropic"` it goes to Anthropic. `rentalkit assistant status` says which before you use it. It never sends a message.
- Export files are written only when you ask, readable by you only, and uploaded by you. A per-guest file holds personal data: delete it after the upload.
- Retention is yours to decide: `retention_days`, `docs purge`, `guests purge`. Days count from the end of the stay. Purging a guest erases the personal data and keeps the nationality, so past head counts stay right. No legal assumption is built in.
- Logs and the audit table hold ids, counts and sizes only: no message text, guest names, document contents, prompts, drafts, tokens or secrets. Auth headers are redacted in debug output.
- Message text and guest names from the channel manager are stored unencrypted in the SQLite cache (file mode `0600`).
- `.gitignore` covers the database, spike output and CSV exports. Test fixtures are synthetic; never commit a real API response.

## Layout

```
src/rentalkit/
  cli.py            typer app, thin
  config.py         settings, paths, guard rails, backend selection
  secrets.py        OS keychain, or encrypted file for containers
  models.py         Reservation, Message, Attachment, Guest, InvoiceLine, PriceRange, CalendarDay
  countries.py      ISO country codes
  store.py          SQLite cache + audit log
  backends/         base.py (protocol, capabilities), factory.py, http.py, beds24.py, hospitable.py, smoobu.py
  services/         reservations, reports, prices, messages, documents, invoices, sync,
                    idscan (document reader), guests (register), exports (profiles),
                    knowledge (past answers), assistant + assistant_local + assistant_claude
  templates/        message templates
  web/              FastAPI app, pages, stylesheet
docs/examples/      example export profiles with invented codes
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
