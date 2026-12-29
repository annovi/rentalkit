# rentalkit

A Python toolkit for short-term rental hosts. Airbnb gives individual hosts no API, so
rentalkit talks to a channel manager that is an approved Airbnb software partner and
puts the same commands on top of whichever one you use:

| Backend | Status |
|---------|--------|
| Beds24 (API V2) | Follows the published API description. Tested against mocks only. |
| Hospitable (Public API v2) | Follows the published API description (as of December 2026). Tested against mocks only. |
| Hostex (OpenAPI v3) | Follows the published API reference (as of December 2026). Tested against mocks only. |
| Smoobu | Follows the vendor's API documentation. Tested against mocks only. |

"Tested against mocks only" means: the tests in this repository never talk to a real
account. Run the [spikes](#before-trusting-it-the-spikes) on yours before you rely on it.

One backend is active at a time, chosen in the config file. Switching needs only a
config change and new credentials: everything stored locally is keyed on the Airbnb
confirmation code, so messages, documents and reports survive the switch.

What it does:

- **Reservations**: sync and list.
- **Monthly guest report**: bookings, arrivals, nights, guest-nights, occupancy, optionally by guest country.
- **Prices from CSV**: diff against the live calendar, write on confirmation, verify, audit.
- **Price periods**: the named periods of a price file are kept, compared with the live calendar, written again for the year after, and taken out of the calendar again.
- **Price history**: every price that is written or read is kept with what the night cost before: the changes, numbers for each month and each period, earlier prices as a price file again.
- **Calendar**: month by month, which nights are reserved, blocked or open (with the price of an open night), the open nights no stay fits in because of the minimum stay, a summary of each month and its stays.
- **Open & block dates**: the nights that cannot be booked, blocked or reserved; choosing nights on a month (reserved ones are grey and cannot be chosen) and blocking or opening them, after a dry run and a typed confirmation.
- **Update button**: with the published image and a small updater next to it, *Update now* on the Overview pulls the newest version and starts it.
- **Messages**: sync threads, inbox, reply with free text or a template.
- **Guest documents**: every attachment guests send (typically ID photos) is saved encrypted on local disk.
- **Guest register**: passports, ID cards and driving licences are read on your own machine and proposed as guests for you to check.
- **Export files**: files for a statistics office or a guest registration portal, described by small profile files. You install a profile somebody already wrote, or write one once.
- **Knowledge base**: the questions guests asked before and what you answered, searchable.
- **Reply assistant**: suggests a reply from a model on your own machine or from Claude. It only ever drafts: you read, edit and send.
- **Ledger**: one row per stay with its income, its guests, its documents and what the cleaner charged for it, with totals per month and year, on a page, in the terminal or as a CSV file. A number that is not known is left blank, never written as zero.
- **Invoices**: per-booking financial lines exported as CSV or JSON.
- **Cleaning statement**: the cleaner's monthly statement, typed, pasted or read from a picture, checked against the stays: one cleaning after each stay, at the fee agreed for the number of guests. A picture is read on your own machine, or by the model of the reply assistant when you choose that in the config file.
- A **CLI** and a **web interface** over the same code, on a laptop or in one Docker container.

Nothing remote is ever changed by default. Price writes need `--apply` and a typed
confirmation; messages need `--send`; the web pages always show a preview first; export
files are written for you to upload yourself.

Contents: [First evening](#first-evening-from-nothing-to-a-working-setup) ·
[Routine](#routine) · [Updating](#updating-from-an-earlier-version) ·
[Configure](#configure) · [Commands](#commands) ·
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

5. **Check that the adapter matches your account.** The adapters follow each vendor's
   published API description, and the tests run against mocks. Run the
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

8. **Optional extras**, each on its own: [export profiles](#export-files)
   (`rentalkit export install <folder or zip>`, or *Exports* > *Install profiles* in the
   web interface), [knowledge base](#knowledge-base) (`rentalkit kb build --history 365`),
   [reply assistant](#reply-assistant).

9. **Keep it running.** A picture a guest sends may be handed out by the platform for a
   limited time only, so the sync should run every 20 minutes on a machine that does not
   sleep: see [Running it on an always-on machine](#running-it-on-an-always-on-machine).

## Routine

| When | What | Where |
|------|------|-------|
| Every 20 minutes, by itself | Reservations, messages, documents, reading new documents | `rentalkit sync --all`, or the container |
| When a guest writes | Read, look at similar past answers, optionally ask for a draft, preview, send | Web: *Messages* |
| When a picture a guest sent is not there | Open the conversation and press the download button, or try all missing ones again; if it still fails, the page says why. For the pictures of earlier stays: *Fetch the pictures of earlier stays* | Web: *Messages*, *Documents*; `rentalkit docs sync --retry-missed`, `rentalkit docs sync --past`, `rentalkit docs check` |
| When the Overview says that the last sync had an error | Read the line under *Last sync*. Most errors need nothing done, because the next run tries again; a rejected token needs a new one | Web: *Overview*; `rentalkit auth status`, `rentalkit auth setup` |
| Before each arrival | Check the guests read from the documents, add what is missing, mark as checked | Web: *Guests* |
| When a registration is due | Write the per-guest file for the arrival day, upload it yourself, delete it | Web: *Exports* |
| Once a month | Statistics file for the month, upload it yourself; monthly report | Web: *Exports*, *Report* |
| Once a month, when the cleaner hands in the statement | Read the picture or paste the lines, look them over, save; then read the check: a fee that differs, a stay without a line, a line without a stay | Web: *Cleaning*; `rentalkit cleaning read`, `rentalkit cleaning import` |
| When prices change | Edit the CSV, dry run, apply | `rentalkit prices push`; Web: *Prices* |
| Once a year | Make the price file of the next year from the saved periods, look at it, dry run, apply | `rentalkit prices periods reuse`, `rentalkit prices push`; Web: *Prices* |
| A night should not be bookable, or a blocked one should be again | List the closed nights; block or open the nights of a span | `rentalkit calendar closed`, `rentalkit calendar block --from ... --to ...`, `rentalkit calendar open --from ... --to ...`; Web: *Calendar*, *Open & block dates* |
| A new version is out (container) | Pull the newest image and start it | Web: *Overview*, *Update now* (see [Update button](#update-button)) |
| After changing a price on the platform itself | Read the calendar, so that the change gets into the price history | `rentalkit prices history record`; Web: *Prices*, *Price history* |
| Now and then | `rentalkit auth status`; back up the data folder and the key; purge old documents | |

## Updating from an earlier version

```sh
git pull
uv sync
```

There is no migration step. The database is upgraded in place the first time a command
or the web interface opens it, and the stored documents stay as they are. With the
container, see [Updating the container](#updating-the-container) and the
[Update button](#update-button). After an update that
brought the price history, see
[Checking that the history is kept](#checking-that-the-history-is-kept).

An earlier version stored the conversations of older stays as text only and kept no
record of the pictures in them, so no command knew afterwards that those pictures
exist. Fetch them once after updating:

1. `uv run rentalkit docs sync --past` reads those stored conversations again, which
   tells it what they hold, and downloads their pictures. It prints
   "Read N earlier conversation(s) again to find their attachments." and how many
   documents it stored. A picture the earlier version had given up on in one of these
   conversations is tried again with them. One run reads up to 300 conversations: as
   long as it also says how many more are still to be read, run it again. A conversation
   that cannot be read at that moment is named by its code and tried again after the
   others have been read. One that the platform itself refuses a second time (it
   answers HTTP 404 for it, say, or HTTP 403 for that conversation alone) is put aside:
   it is no longer counted among the ones still to be read, so the reading comes to an
   end. Every run with `--past`, `docs check` and the *Documents* page name it with that
   answer, and `docs sync --reservation` asks for it again.
2. A stay whose conversation was never read has nothing stored to start from. The same
   command says how many ended stays are in that state and names the command that reads
   them, with the number of days filled in: `uv run rentalkit messages sync --days N`.
   Run it. `uv run rentalkit docs sync --reservation HMXXXXXXXX` does the same for one
   stay.
3. `uv run rentalkit docs check` then says what became of every attachment, and why
   for each one that is not stored. `uv run rentalkit docs sync --retry-missed` tries
   again whatever is still listed as missed.

In the container the same commands run as
`docker compose exec rentalkit rentalkit docs sync --past`. In the web interface the
*Documents* page says how many stored conversations are still to be read and has the
button *Fetch the pictures of earlier stays*, which reads 25 of them at a press. The
page of such a conversation says that its pictures are not known yet, and the button
under its messages reads that one conversation again.

With `retention_days` set, a picture fetched now for a stay that ended longer ago than
that is kept for that many days from today, and it is not read for guest data unless you
ask for that stay (see [Guest register](#guest-register)).

What no tool can do: a picture that the platform no longer hands out, or hands out only
in a form that needs the platform's own login, cannot be downloaded. `rentalkit docs
check --try 5` shows what the platform answers for five of the missing ones. Save such a
picture from the booking site and file it with `rentalkit docs add HMXXXXXXXX <files>`.

What else is different after the update:

- **A sync reads more conversations.** It reads those of every stay that touches the
  days it covers, so a guest in the house is read however long ago the stay began, and
  it looks two years ahead where it looked only as far ahead as back: 30 days for
  `sync --all`, 60 for `messages sync`. The first run stores their messages and
  downloads their pictures, so it takes longer than the runs after it. The reservation
  list is read 24 months ahead where it was read 12.
- **`--ahead` is new** (`--sync-ahead` for `web serve`): how many days ahead the stays
  are read, 730 unless you give it.
- **New documents are read for guest data a few at a time**: about two minutes of a
  run, the newest stays first. After a large download a note says how many are left for
  the next runs; `rentalkit guests scan` reads them all at once.
- **An older conversation can show as unread again.** A scheduled message or automatic
  reply is now told apart from an answer of yours, so a conversation that ends with
  one counts as waiting for you once it has been read again. Mark it read.
- **The lines a run prints have new texts**, with the reason for each thing that could
  not be done (see [Running it on an always-on machine](#running-it-on-an-always-on-machine)).
  A script that reads the log has to follow. `-v` prints rentalkit's own lines only.
- **`prices push` keeps the periods of a file it wrote**, and a price file can have names, a
  weekend price and other header names (see [Prices from CSV](#prices-from-csv) and
  [Periods](#periods)). Files written before the update are not on the list: take them
  over with `rentalkit prices periods import FILE`, or from the calendar with
  `rentalkit prices periods adopt`.
- **Export profiles are checked more strictly.** A profile whose `filename` does not end
  in `.json`, `.csv` or `.txt`, or whose `description` has more than one line, is listed
  as not usable: correct that line in the profile file (see [Export files](#export-files)).

## Configure

```sh
uv run rentalkit config init     # writes ~/.config/rentalkit/config.toml
uv run rentalkit config show
```

`RENTALKIT_CONFIG` overrides the path. The file holds no secrets.

```toml
backend = "beds24"            # beds24 | hospitable | hostex | smoobu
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

# [prices.columns]            # other header names of a price file (see "Prices from CSV")
# price = ["nightly_rate", "price"]

[cleaning]                    # the cleaner's monthly statement (see "Cleaning statement")
# base = 50                   # the fee of one cleaning for up to included_guests guests
# included_guests = 2         # 0: base plus per_extra_guest for every guest
# per_extra_guest = 10        # added for each guest beyond them
counts = "departing"          # departing | arriving: whose number of guests sets the fee
infants = false               # whether infants count as guests
tolerance = 0                 # a difference up to this amount is not reported
day_first = true              # 03/11/2026 is the 3rd of November; false: the 11th of March
reader = "ocr"                # who reads a picture of a statement: ocr = this machine;
                              # assistant = the model of [assistant], and the picture is
                              # sent to it (see "Cleaning statement")
# [cleaning.by_guests]        # or a fee for each size of party: up to 2 guests, up to 4
# 2 = 50
# 4 = 60

[feed]                        # the stays as a calendar for another program, such as a
                              # thermostat (see "Stays calendar")
check_in = "16:00"            # when guests may arrive, at the property
check_out = "10:00"           # when they leave

[beds24]
property_id = 0
room_id = 0
price_slot = "price1"         # the slot the Airbnb connection reads

[hospitable]
property_uuid = ""

[hostex]
property_id = 0
channel = "airbnb"            # the channel whose listing holds the calendar that is read
                              # and written, as Hostex names it (airbnb, booking.com, ...)
listing_id = ""               # only when the property has several listings on that channel

[smoobu]
apartment_id = 0
```

Stay dates and "today" always use `property_timezone`, never the clock of the machine
running the tool. Other paths you can set: `templates_dir` (message templates),
`ocr_data_dir` (the document reader's model), `ocr_language` (default `eng`).

### Credentials

```sh
uv run rentalkit auth setup [--backend NAME]   # hidden prompts, then lists your units
uv run rentalkit auth status                   # is the credential accepted? (see below)
uv run rentalkit backend info                  # capability table of the active backend
```

`auth setup` prints the unit ids to copy into the config file. Credentials go to the OS
keychain (through `keyring`) and nowhere else. Never paste them into files or chats.

`auth status` asks the platform whether it accepts the credential. Beds24 also reports
the scopes of the token, when it expires and the credits left; Smoobu the requests left.
For Hospitable and Hostex the check shows nothing more than that the token is accepted: it
reads the list of properties, so it cannot tell whether the token may write. A write the token may
not make is refused when it is tried, and the message then says that the token is
accepted but may not do this. A credential that is not accepted, and a token that may
not do what was asked, are both replaced by a new one, stored with `rentalkit auth setup`.

| Backend | What to create first |
|---------|----------------------|
| Beds24 | A daily price on the room connected to Airbnb, then an **invite code** (Settings > Marketplace > API, valid 24 hours) with scopes `all:bookings`, `all:bookings-personal`, `all:bookings-financial`, `all:inventory`, `read:properties`. Refresh tokens expire after 30 days unused, so run a sync at least monthly. |
| Hospitable | A paid plan and a **Personal Access Token** with read and write (Apps > API access > Access tokens). A token that is limited to certain network addresses works only from a machine that has one of them. |
| Hostex | A plan with API access (Hostex names its Pro edition) and an **access token** (Host Portal > OpenAPI settings > Add new) with its write permission left on. The token does not expire. A token that may only read becomes one that may write with a switch on that page; nothing has to be stored again. |
| Smoobu | A paid plan and an **API key and secret** (Settings > Advanced > API Keys) with the option *Guest Data (PII)* ticked. The secret is shown only once. Keys unused for 90 days are switched off. |

A paid plan gives you the credential, not a verified adapter: run the
[spikes](#before-trusting-it-the-spikes) first. Where your account answers differently
from the published description, the fix is in the adapter of that backend.

## Commands

Every command accepts a reservation as the backend's id or as the Airbnb confirmation
code (`HMXXXXXXXX`). Run them with `uv run rentalkit ...`.

### Reservations

```sh
rentalkit reservations sync [--from 2026-01-01 --to 2027-12-31]   # default: 12 months back, 24 months ahead
rentalkit reservations list [--from --to] [--status confirmed] [--all] [--csv]
rentalkit reservations upcoming
```

`list` shows confirmed reservations and requests; `--all` adds cancelled and blocked.
A sync stores what the platform lists for the days it asks for, so a booking whose dates
are moved to more than 24 months ahead keeps its old dates here until its new arrival
comes within the 24 months.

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

A price file has one row for each range of nights:

```csv
start_date,end_date,price,min_stay
2026-12-20,2027-01-06,180,4
2027-01-07,2027-01-31,120,2
2027-02-01,2027-03-15,150,
```

or one row for each period, with a name and a price of its own for the nights of Friday
and Saturday (all values here are invented):

```csv
from,to,period,price_sun_thu,price_fri_sat,min_nights,moves
2026-12-20,2027-01-06,Christmas,180,210,4,
2027-03-26,2027-03-29,Easter,160,190,3,easter
2027-05-14,2027-05-17,Long weekend,150,,2,weekday
2027-07-05,2027-08-29,Summer,140,165,3,
```

The columns are found by their header names, in any order; case does not matter:

| Field | Header names | Meaning |
|-------|--------------|---------|
| `start_date` | `start_date`, `from` | The first night, as `YYYY-MM-DD`. |
| `end_date` | `end_date`, `to` | The last night at that price: it is **inclusive**. |
| `date` | `date` | One night. Read only in a file that has neither a first nor a last night: such a file has one row for each night. |
| `price` | `price`, `price_sun_thu` | The price of a night, with a decimal point. In a row with a weekend price: the nights from Sunday to Thursday. |
| `weekend_price` | `weekend_price`, `price_fri_sat` | Optional: the nights of Friday and Saturday. Empty means the same as `price`. |
| `min_stay` | `min_stay`, `min_nights` | Optional: a whole number from 1 to 30. Empty leaves the minimum stay unchanged. |
| `name` | `name`, `period` | Optional: the name of the period, at most 80 characters. |
| `moves` | `moves` | Optional: how the period moves to another year: `date` (also when empty), `easter` or `weekday`. See [Periods](#periods). |

- The separator is a comma, a semicolon or a tab: the one that the header line holds most often.
- The header of a price may end with a currency: `price_eur`, `price_sun_thu_eur` and `price_fri_sat_usd` are read like the names without it. The ending is an underscore and a currency code (the three letters of ISO 4217); a header with another ending, such as `price_min` or `price_old`, is not a price and is left alone like every other column.
- Every other column is left alone: a column `current_price`, say, is never taken for the price. When a file has other columns than `start_date`, `end_date`, `price` and `min_stay`, the dry run and the preview on the *Prices* page say which column was read as what, which columns were not used, and how many periods have a price of their own for Friday and Saturday.
- Columns under other names are named in the configuration, for each field as one name or a list of names. The first one that the file has is read, before the names of the table:

  ```toml
  [prices.columns]
  price = ["suggested_price", "price"]
  min_stay = "nights"
  ```

  The keys are the fields of the table; any other key is a configuration error.
- Two columns that stand for the same field (`price` and `price_sun_thu_eur`, say) are an error that names both, unless `[prices.columns]` says which one to read. A file needs a first and a last night (or `date`) and a price: the error names what is missing and the header names that would do.
- In a file with one row for each night, consecutive nights with the same name, minimum stay and `moves` are put together. When their nights from Sunday to Thursday have one price and their nights of Friday and Saturday have one price, they are one period; otherwise they are split where one of these two prices changes. A night with a price of its own, a holiday inside a season, is then a period of one night, and the nights before and after it are two periods that keep their weekend price.
- Gaps between ranges mean "do not touch".
- All problems are reported together with line numbers: bad dates, a first night after the last, rows that share a night, first nights in the past, prices outside the guard rails, a minimum stay outside 1 to 30, a `moves` that is none of the three words, a name that is too long.
- A range that covers nights already reserved gives a warning, not an error. The dry
  run looks in two places: the reservations stored here, and the calendar it has just
  read from the platform. Nights the calendar gives as reserved or blocked and that
  no stored reservation covers are named as well (Hospitable says which of the two; the
  other platforms only say that a night cannot be booked). The price is written for
  those nights all the same: it opens no night and changes nothing for a booking that
  exists.
- Prices are shown with the decimals they have, at least two and at most four: `120.00`, and `45.505` in a currency with three decimals.
- After writing, the calendar is read again, every date is checked, and an audit record (time, backend, CSV hash, before, after) is stored in SQLite. The record is stored for every write that was sent, also when the reading after it fails or you interrupt the command: the error then says what is known, that the platform took the prices and only the check is missing, or that the write itself was interrupted. Look with `prices show` before you write a second time.
- After a write that the platform took (verified, or taken and not shown yet), the periods of the file are saved: `rentalkit prices periods` lists them (see [Periods](#periods)). A dry run saves nothing, and neither does a write that failed. With `--apply` on a file whose prices the calendar already shows, nothing is written and the periods are saved. A file that is saved a second time does not undo what you set on the list and the file has no column for (see [Periods](#periods)).
- Hospitable takes a write and applies it in the background. The command says so before it waits, and the calendar is read again for up to a minute: let it finish. If the new values still do not show then, the answer is "took the prices and applies them in the background": nothing was refused and nothing is verified yet. Look again with `prices show` a few minutes later before you write a second time.
- Hospitable takes prices up to 1,095 days ahead, and a price must be a whole number of the currency's smallest unit (cents for EUR, whole units for JPY). A file that goes further, or holds a price such as `133.333` for a calendar in EUR, is refused in the dry run and in the preview on the *Prices* page: the message gives the last date that can be written, or the price and its dates.
- When the platform refuses a write, the message gives its reason. On Hospitable it adds that nothing was changed; on a platform that writes at once it lists the dates that do not hold the new price, or says that every date shows the new values. A long file is sent to Hospitable in parts of 60 dates: if a later part fails, or an answer is lost on the way, the message says so and that the dates sent before may still change, so read the calendar again before you write a second time.

### Periods

A period is what one row of a price file says: a first and a last night, a price,
optionally a price of its own for the nights of Friday and Saturday, a minimum stay and
a name. rentalkit keeps the periods it wrote, and the ones you take over, in its own
database, so that they can be listed, compared with the live calendar, written again for
the year after, and taken out of the calendar again.

```sh
rentalkit prices periods [--year 2027] [--name Christmas]    # the list; the platform is not asked
rentalkit prices periods check [--days 365] [--base 100] [--weekend-base 120]
rentalkit prices periods import prices_2026.csv
rentalkit prices periods adopt --from 2027-07-05 --to 2027-08-29 [--name Summer]
rentalkit prices periods adopt --other [--days 365] [--base 100] [--weekend-base 120] [--name Calendar]
rentalkit prices periods set Easter [--year 2027] [--name "Easter week"] [--moves easter]
rentalkit prices periods reuse --year 2028 [--years 1] [--raise 3] [--round 5] --out prices_2028.csv
rentalkit prices periods reuse --from 2028-06-01 --to 2028-09-30 --out summer_2028.csv
rentalkit prices periods remove "Long weekend" [--year 2027]     # dry run
rentalkit prices periods remove --id 7 [--price 100] [--weekend-price 120] [--min-stay 2 | --keep-min-stay] --apply
rentalkit prices periods forget Christmas --year 2026
```

**The list.** A period gets on it in one of three ways, which the list shows as its origin:

| Origin | How it got there |
|--------|------------------|
| `push` | `rentalkit prices push FILE --apply`, or the *Prices* page: the periods of a file that the platform took. |
| `file` | `rentalkit prices periods import FILE`: the periods of a file, without writing it. First nights in the past are allowed here, so the file of last year can be taken over. |
| `calendar` | `rentalkit prices periods adopt`: the prices that the live calendar shows. With `--from` and `--to` those of one span; with `--other` every price that `check` lists under other prices. The platform is only read. |

The saved periods never share a night. A period that is saved takes its nights from the
ones saved before it; those keep their other nights, as one or two pieces, or are gone.
So the list says, for each night, what was last written or taken over.

What you set on the list with `set` stays when the same period is saved again and its
source does not say otherwise. A period that takes the place of a saved one with exactly
its nights keeps that one's `moves` when the file has no `moves` column, and its name
when the file has no column for names; the command says so. A file that has the column
is taken at its word, also where the cell is empty, and the command says where that put
another name or another way to move in the place of one you had set. `adopt` keeps
`moves` the same way, and the name unless you give one with `--name`. A period with
other nights is another period and starts as its source says.

The list is grouped by name and then by year; the year of a period is the year of its
first night. `set`, `remove` and `forget` take the periods with a name (case does not
matter), with `--year` those of one year only, or single periods with `--id` and the
ids of the list (`--id` can be given several times). A name that matches nothing is an
error that lists the names there are. `set` changes the name or the way the periods
move; only the list changes. The options of a command stand after its name: `--year` or
`--name` before it are those of the list, and the command is then refused, so that it
does not run on the periods of every year.

**What the calendar holds.** `check` reads the calendar once, from today on, and changes
nothing. For every saved period it says how many of its nights do not show its price
(or its minimum stay, where the calendar shows one), the first such night, and what
they show instead. Then come the other prices: the nights outside every saved period
that cost neither the ordinary price of a night nor the one of the weekend. Hospitable
says these two prices itself; for Beds24, Hostex and Smoobu give them with `--base` and
`--weekend-base`. When Hospitable does not give them, a note says so. Without an
ordinary price every night outside the saved periods is listed, a note says so, and
`adopt --other` is refused.

`adopt` groups the nights it takes over like a file with one row for each night:
consecutive nights with the same minimum stay, one price from Sunday to Thursday and
one for Friday and Saturday are one period; where one of these two prices changes, the
next period begins.

**For the year after.** `reuse` writes a price file made of the saved periods, moved by
whole years (`--years`, 1 unless you say otherwise): `--year 2028` makes the file for
all nights of 2028 from the periods of 2027. Nothing is written to the platform and
nothing is saved: look at the file, then run `rentalkit prices push` with it. An
existing file is replaced, and the command says so. A period that goes on beyond the
span (a Christmas across the turn of the year, with `--year`) is cut at its ends, and
a note names the nights of it that are not in the file. With `--from` and `--to` a span
can hold such a period whole. A period moves in one of three ways:

| `moves` | The period in the other year |
|---------|------------------------------|
| `date` | The first and the last night keep their day and month. 29 February becomes 28 February in a year without one. This is the way of a period that says nothing else. |
| `easter` | The first night keeps its distance in days from Easter Sunday (of the western churches); the length stays. |
| `weekday` | The first night goes to the same day and month and from there to the nearest day with the weekday it had, at most three days away; the length stays. |

The command prints notes about what it did:

- Where two moved periods share nights, `easter` comes before `weekday`, and `weekday` before `date`; of two that move the same way, the one that starts later comes first. The other one keeps its remaining nights. The note names both periods and the nights.
- A period that moves with Easter, or keeps its weekday, leaves the nights it lay on. Where the same period lies on both sides of them (the same name, prices and minimum stay), they are nights of that period again, and a note says so. Where it lay between two different periods, or at the end of one, these nights are in no period of the file: a note names them, because a push of the file leaves them as the calendar has them. The same note names a 29 February between two periods that followed each other in a year without one.
- Nights before today are left out; the note says how many.
- Nights of the file that lie in a saved period already, at another price, are named: a push of the file writes the new price over them. This happens with `--year` for the first nights of January, when the Christmas they belong to is saved whole.
- `--raise 3` raises every price by 3 per cent. Prices are rounded half up to a whole multiple of `--round` (1 unless you say otherwise; 5, 0.5 and 0.01 work), also without a raise: a note says so when that changed a price.
- A saved period that would end in the year 9999 or after it (a year typed wrongly, or 9999 written for "from now on") cannot be moved to another year: it is left out, and a note names it.
- A minimum stay that a price file cannot say (more than 30 nights, taken over from the calendar with `adopt`) is left out of the file, and a note names the periods: a push then leaves the minimum stay of their nights as the calendar has it.
- A period of at most ten nights that keeps its dates and holds Easter Sunday of its own year gets a note: with `moves` = `easter` it would follow Easter.
- Periods that had only nights of Friday and Saturday, keep their dates and lie on other weekdays in the other year get a note: with `moves` = `weekday` they would keep their weekdays. A price for Friday and Saturday is better kept as the weekend price of a longer period.

A price that leaves the guard rails is an error that names the period, the price and
the guard rail. When no saved period has a night in the span, the error says under
which years there are saved periods. In both cases no file is written.

**Taking a period out of the calendar.** No platform can clear a price through its API.
`remove` therefore writes the ordinary price back, as a fixed price, over the nights of
the periods from today on. Those nights then hold a price of their own, like any other
price written from here: a later change of the base price on the platform may not reach
them. Default is a dry run that prints the periods and the changes like `prices push`.
With `--apply`: the typed word `apply`, the write, the reading after it, an audit
record, and then the periods are taken off the list. When the write fails, the periods
stay on the list. When the calendar already shows the ordinary price on every night,
nothing is written and `--apply` takes the periods off the list.

- The price written is `--price` (and `--weekend-price` for the nights of Friday and Saturday) when given; they must be inside the guard rails. With `--price` alone every night gets that price. Otherwise it is what the platform says a night costs when no price is set for it, and its weekend rate for Friday and Saturday where it has one. Hospitable says both; for Beds24, Hostex and Smoobu `--price` is needed.
- A period that lies wholly in the past cannot be removed: there is nothing to change in the calendar. `forget` takes it off the list.
- `forget` takes periods off the list and does not touch the calendar: the prices on their nights stay as they are there.

**Minimum stays.** A price file, a saved period and a write to the calendar hold one
minimum stay for a night, the same for every channel. What is known beyond that, and
what is not:

- `remove` writes a minimum stay only on the nights of periods that had one, and not with `--keep-min-stay`. It writes `--min-stay` when given, otherwise the default of the platform for the weekday of the night.
- Hospitable says its default minimum stay, for each weekday, in the availability settings of the property, and which channels have a minimum stay of their own there. When a default is written and a channel has one of its own, a warning names the channel: the value written is the default, so look at the calendar of Hospitable afterwards. What such a channel shows after a write is not known here.
- Beds24, Hostex and Smoobu do not say their default through the API as it is used here. `remove` then leaves the minimum stay of these nights as it is and says so; give the one to write with `--min-stay`.
- `check` compares the minimum stay of a period only on the nights where the calendar shows one.
- When the weekend rate of the platform is written back, and its calendar of the coming eight weeks shows that rate on other nights than Friday and Saturday (or the nightly rate on those two), a warning says that the weekend nights of this platform differ from what is assumed here. Give `--price` and `--weekend-price` then, or look at the calendar afterwards.

**Hospitable's rule-sets.** A rule-set in Hospitable bundles a percentage on the price,
a minimum and a maximum stay, the weekdays for check-in and check-out and discounts, and
is put on dates in Hospitable's calendar. Rule-sets are not part of the public API, so
rentalkit can neither list nor delete them. For prices the published API has only
these: read the calendar; write the calendar (price, availability, minimum stay,
check-in and check-out flags and a note for each date); read the base and the weekend
nightly rate; read the availability settings. The percentage of a rule-set is applied on
top of a price written through the API. Rule-sets are listed, taken off dates and
deleted in Hospitable's own calendar screen. `rentalkit prices periods check` and
`rentalkit backend info` say so in one line.

The *Prices* page of the web interface has the same under *Saved periods* (the list,
with a form for the name and the way to move, *Remove from the calendar* with a preview
and the typed word, and *Forget*), *Take over periods from a file*, *File for another
span* (the file as a download, or shown on the page first with its notes) and *What the
calendar holds* (the check, with a form to save each run of other prices as a period and
one for all of them).

### Price history

Every night has a history: what it costs, and what it cost before. It is a table of the
same SQLite database (`price_history`), and rows are only ever added to it: a night gets
a new row whenever it is written or read with another price or minimum stay than its
newest row says, and the earlier rows stay as the earlier versions.

```sh
rentalkit prices history [--from 2027-07-01] [--to 2027-08-31]   # numbers and changes; the platform is not asked
rentalkit prices history --night 2027-08-14                      # every version of one night
rentalkit prices history record [--days 365]                     # read the calendar, keep what differs
rentalkit prices history file [--as-of 2026-12-03] [--from ...] [--to ...] --out old_prices.csv
rentalkit prices history csv [--from ...] [--to ...] --out price_history.csv
```

**What fills it.** Nothing has to be switched on:

- Every price write (`prices push --apply`, the *Prices* page, taking a period out of
  the calendar) keeps the calendar as it was read before the write, and what it held
  after it, with the number of the audit record.
- Every reading of the calendar keeps what differs from the history: the dry run of a
  price file, `prices show`, the calendar on the *Prices* page, `prices periods check`
  and `adopt`, and `prices history record`, which is there for nothing else.
- The price writes made before this table existed are read once from the audit log, the
  first time the history is opened or written: so it starts with the first write ever
  made here, dated as that write was.

A price changed on the platform itself is not known here until the calendar is read
again. It then gets a row with the source `calendar`, dated with the reading: when it
was changed there is not known. Run `rentalkit prices history record` after such a
change, or let a scheduled job do it once a day; it only reads.

**What it shows.** Without a command, three tables:

- *By month* and *by saved period*: the nights known, what a night costs now on average,
  the lowest and the highest price, what the same nights cost on average when they were
  first seen, the change between the two in per cent, how many of the nights have
  changed, and at how many moments. A night is counted under the saved period it lies in
  today (see [Periods](#periods)); the nights in none are the last row.
- *Changes*, newest first (`--limit 30`): consecutive nights that went from one price and
  minimum stay to another at the same moment are one row, with the source (`calendar`,
  or `csv` and `periods.remove` for a write made here, with its audit record).
  `--first-seen` also lists when each night was first seen.

**Earlier prices again.** `prices history file` writes the prices as a price file with
the names of the saved periods: as they are now, or with `--as-of` as they were at the
end of a day (in the time zone of the configuration) or at a moment
(`2026-12-03T10:15`). Nothing is written to the platform. The file goes to
`rentalkit prices push` to set the earlier prices again (dry run first, as always), or
to `rentalkit prices periods import` and then `prices periods reuse` to use them for
another year. Nights that were not known at that time are not in the file, and a first
night in the past is refused by `prices push` like in any other file: cut the file with
`--from`.

**For statistics.** `prices history csv` writes one row for each version of each night:
`night,weekday,price,min_stay,period,seen_at,source,audit_record`. `seen_at` is in UTC.

The *Price history* page of the web interface (linked at the top of *Prices*) has the
same: the three tables, a span of nights to narrow them, *Record the calendar now*, the
earlier prices of a day as a download, and all rows as CSV.

#### Checking that the history is kept

Once after updating to a version with the price history, on every machine that runs
rentalkit (in a container, each command starts with `docker compose exec rentalkit`):

1. `rentalkit prices history record` reads the calendar of the next 365 nights and says
   how many nights it read and how many were new or changed. The first run keeps every
   night with a price: this is the starting point. On the web: *Prices*, *Price
   history*, *Record the calendar now*.
2. `rentalkit prices history` now shows the months with their nights and prices.
3. Run `rentalkit prices history record` again: it says 0 new or changed. The rows of
   the first run were kept, and a night only gets a new row when it changes.

The history is in the database file, so it lives where that file lives (`data/` of the
container) and is in every backup of it. Each database has its own history: a price
pushed from a laptop is in the history of the laptop as a write, and in the history of
another machine only as a changed night at its next reading of the calendar. For one
complete history, push prices from one machine, the one that is always on. Do not copy
the database file from one machine to another to merge them: the guest records in it
are encrypted with the key of the machine that wrote them.

### Closed nights: blocking and opening

In short:

- **List** the closed nights: `rentalkit calendar closed`.
- **Block** nights: `rentalkit calendar block --from 2027-07-03 --to 2027-07-05` is a
  dry run; add `--apply` and type `block` to write.
- **Open** nights: `rentalkit calendar open --from ... --to ...` works the same way,
  with the word `open`.
- **Web:** *Calendar*, *Open & block dates*: click the first and the last night on the month,
  then *Show what would change*. *Calendar*, *Calendar* shows the months: reserved, blocked
  and open nights; a click on an open or blocked day leads to the same page.
- On Hostex the block is written to the calendar of the property, and Hostex passes it
  on to Airbnb and every other connected channel. The Hostex token needs its write
  permission switched on.
- Opening never touches a reserved night: the reservations are read from the platform
  first.
- Try one night first and look at it on the platform and on the channel.

The rest of this section says the same in full.

A night of the calendar cannot be booked because it is *reserved* (a stay) or because
it is *blocked* (closed by hand, by an imported calendar or by a setting of the
platform). Hospitable says which. Hostex, Beds24 and Smoobu only say that a night
cannot be booked: there a night that lies in a stay counts as *reserved*, and any other
one is listed as *closed*.

```sh
rentalkit calendar closed [--from 2027-07-01] [--to 2027-08-31] [--days 365] [--blocked]
rentalkit calendar block --from 2027-07-03 [--to 2027-07-05]           # dry run
rentalkit calendar block --from 2027-07-03 --to 2027-07-05 --apply     # asks for the word block
rentalkit calendar open --from 2027-07-03 [--to 2027-07-05]            # dry run
rentalkit calendar open --from 2027-07-03 --to 2027-07-05 --apply      # asks for the word open
```

`calendar closed` reads the calendar (from today for 365 nights, unless told otherwise)
and lists the closed nights as runs with the reason. `--blocked` leaves the reserved
ones out. Nothing is written. Where the platform gives no reason, its reservations are
asked too, to tell the reserved nights.

`calendar block` closes the nights of a span that can be booked now, and `calendar
open` makes closed nights bookable again. Both are writes, with the rules of a price
write:

- Without `--apply` it is a dry run: it reads the calendar and lists what would
  change. With `--apply` it asks for the word `block` or `open` first.
- **Opening never touches a stay.** A night the platform calls reserved is left alone,
  and so is every night that lies in a stay: the reservations are asked from the
  platform for the plan, at that moment, so that a booking made a minute ago counts
  although it is not stored here yet. If they cannot be asked, there is no plan and
  nothing is opened. The nights left closed are named in a note.
- Blocking leaves a night that is closed already as it is.
- Only the availability is sent. The price and the minimum stay of a night stay as
  the calendar holds them, and an opened night can be booked at once at that price:
  look at it first (`rentalkit prices show --from ... --to ...`), and push a price
  before opening if it is not the one you want.
- After the write the calendar is read again (for up to a minute where the platform
  applies a change in the background), and an audit record `calendar.open` or
  `calendar.block` is stored however the write ended. Nights that still show the old
  state are named. A night that a setting of the platform closes (advance notice, days
  between stays, how far ahead the calendar is open) or an imported calendar blocks is
  closed again by them, and that is changed on the platform itself.
- Nights in the past and nights further ahead than the platform takes calendar changes
  are refused in the dry run already.

Where it works (`rentalkit backend info`, row `set_availability`):

| Backend | Blocking and opening |
|---------|----------------------|
| Hospitable | On the calendar of the property; only the availability of the night is sent. |
| Hostex | On the calendar of the property (its "master calendar"), not on one listing: Hostex passes the change on to every connected channel, in the background, and says in its Host Portal, not here, when a channel did not take it. The token needs its write permission. |
| Beds24, Smoobu | Not supported: the closed nights are listed, a block or an opening is refused. |

Both follow the published API descriptions and have not been run against a real
account: block or open one night first and look at the calendar on the platform and on
the channel.

The *Open & block dates* page of the web interface (in the menu under *Calendar*, and
linked at the top of *Prices*; its address was `/prices/closed` and is `/calendar/closed`)
has the same: a month to choose the nights on (a reserved night is grey and cannot be
chosen; the first click is the first night, the second the last), the form with the
nights chosen filled in, the list with a button *Open…* on each run that is not
reserved, then the preview and the word `block` or `open`.

A night can be open and still impossible to book: a stay has to begin on a night whose
minimum stay fits in the open nights up to the next closed one. Five free nights between
two stays with a minimum stay of seven cannot be booked at all, and a channel such as
Airbnb shows them greyed out. The *Calendar* page marks such nights (*min 7*, a dashed
edge) and counts them per month; the fix is a shorter minimum stay for those nights
(*Prices*, or `rentalkit prices push` with a `min_stay` column). A rule that lives on
the channel itself (a custom setting or a check-in rule on Airbnb, a night Airbnb
blocked after a booking request expired) is not seen here and is changed there.

### Messages

```sh
rentalkit messages sync [--days 60] [--ahead 730]   # stays that touch the days from 60 days ago to two years ahead; then downloads attachments
rentalkit messages inbox [--unread]
rentalkit messages show HMXXXXXXXX
rentalkit messages templates
rentalkit messages send HMXXXXXXXX --template welcome_en          # preview only
rentalkit messages send HMXXXXXXXX --text "See you at 15:00" --send
rentalkit messages mark-read HMXXXXXXXX
```

A sync reads the conversations of the stays that touch the days from `--days` ago to
`--ahead` days from now: every stay that has not ended before the first of those days
and does not begin after the last. A guest who is in the house is read however long ago
the stay began. `--days` is 60 here, and 30 for `sync --all` and for the web interface.
`--ahead` is 730, two years, because guests write and send their documents when they
book; it is used as given, also when it is smaller than `--days`.

Templates are Jinja2 plain-text files named `<name>.txt.j2`. Your own go in
`~/.config/rentalkit/templates/` and override the packaged ones (`welcome_en`,
`id_request_en`, `checkout_en`). Variables: `guest_first_name`, `guest_name`, `arrival`,
`departure`, `nights`, `guests`, `adults`, `children`, `code`; filter
`{{ arrival | datefmt("%d/%m/%Y") }}`. An unknown variable is an error, not a blank.
Where the backend cannot mark messages read, the read state is kept locally. A text that
still holds a `[TO CHECK: ...]` note from the reply assistant is refused until you
replace the note.

Hospitable takes a message and delivers it in the background. The message is shown at
once as you sent it, marked "being delivered", and a later sync puts the platform's own
copy in its place. If a sync that runs five minutes or more after you sent it does not
find it in the conversation (with the 20-minute schedule that is within about 25
minutes), the conversation page and `messages show` say from then on that it may not
have reached the guest: look on the booking platform before you write again. Opening a
page does not ask the platform: only a reading of the conversation can tell, and a sync
is what reads it. Every sync reads a conversation that holds such a reply until the
platform's copy has taken its place or the note has been dropped, also when the stay is
outside the days the sync covers (then the text only, without downloading pictures).
The note stays for a week, counted from the reading that set it, and is then dropped.
A reply whose conversation could not be read at all for a day after you sent it (the
platform no longer hands that conversation out, or the stay is not known from the
channel manager in use) gets the same note, worded "could not be read since", and is
dropped a week later as well; a reading that works in between still settles it. A reply
whose answer was lost on the way (the error says that it may have gone out) is on record
in the audit table like one that was taken.

A scheduled message or an automatic reply that the platform sent in your name is shown
with the sender `automatic`. It is part of the conversation, but it does not count as
your answer: the guest's message stays unread, and the knowledge base does not learn
from it.

A picture or file a guest sent is not shown inside the conversation: it is downloaded,
stored encrypted and listed above the messages. Under the message it came with, the
conversation page says what became of it (stored, not downloaded yet, could not be
downloaded and why); see [Guest documents](#guest-documents).

### Guest documents

```sh
rentalkit docs sync                          # download what is waiting
rentalkit docs sync --retry-missed           # also what could not be downloaded before
rentalkit docs sync --past                   # also the pictures of earlier stays whose conversations are stored here
rentalkit docs sync --reservation HMXXXXXXXX # one stay, however old: ask again, download all of it
rentalkit docs check [--reservation HMXXXXXXXX] [--try 5]   # what became of each attachment, and why
rentalkit docs dismiss HMXXXXXXXX [--message ID]            # stop reporting what you dealt with yourself
rentalkit docs list [--reservation HMXXXXXXXX]
rentalkit docs open 12                       # decrypts to a temp file, removes it afterwards
rentalkit docs add HMXXXXXXXX passport.jpg id-back.pdf   # a file that came another way, up to 25 MB
rentalkit docs purge --older-than 90         # dry run
rentalkit docs purge --older-than 90 --apply
```

Files are stored as
`<docs_dir>/<arrival YYYY-MM>/<airbnb_code>_<lastname>/<message_id>_<n>.<ext>.enc`.
The type comes from the file content and the same content is never stored twice: a
file that is sent, or added by hand, for a second stay is listed under both and kept
until the later one is over. `purge` counts the days from the end of the stay, or from
the day the file was stored when that is later, as it is for a picture of an earlier
stay that was fetched only now. See [Security and privacy](#security-and-privacy).

**Which pictures are downloaded.** A sync downloads the attachments of the stays that
touch the days it covers: from `--days` ago (30 for `sync --all`, 60 for
`messages sync`) to `--ahead` days from now (two years, because guests write and send
their documents when they book). A stay counts when it has not ended before the first
of those days and does not begin after the last, so the pictures of a guest who is in
the house are downloaded however long ago the stay began. Conversations of other stays,
read for the knowledge base or because a reply of yours has not shown up in them yet,
are text only: their pictures are known and shown as "not downloaded".
You fetch them stay by stay with `docs sync --reservation` or the button on the
conversation page, or all at once with `docs sync --past`.

**Pictures of earlier stays.** `docs sync --past` starts from the conversations that are
stored here. One that has no reading on record, because an earlier version stored it as
text only, is read again first: only that tells which pictures it holds (see
[Updating from an earlier version](#updating-from-an-earlier-version)). A stay whose
conversation was never read has nothing stored to start from: `docs sync --past` and
`docs check` say how many ended stays are in that state and name the command that reads
them, `rentalkit messages sync --days N` with the number of days filled in. In the web
interface the conversation page of such a stay has the button *Read this conversation
and download its attachments*, and the *Documents* page says how many such stays there
are, with links to the ten that began last. While stored conversations wait to be read
again, or pictures of earlier stays are known and not downloaded, that page also has the
button *Fetch the pictures of earlier stays*: it does what `docs sync --past` does, for
25 conversations at a press, and says how many are left. A conversation the platform
refuses twice is put aside instead of being offered again and again: `docs sync --past`
at every run, `docs check` and the *Documents* page name it with the platform's answer,
and the button on its conversation page, or `docs sync --reservation`, asks for it once
more. A file over 50 MB that was left out is listed on the *Documents* page too.

**How a download works.** A channel manager hands out a picture as a link. How long a
link works is not the same everywhere and not always written down: Beds24's
documentation says about an hour; Hospitable's published API description says nothing
about it. That is why a link stored earlier is never relied on. A sync reads the
conversations of its days and then asks for their new pictures with the links those
readings gave; a link that is refused by then gets one new reading of its conversation
in the same run. Anything that is still waiting later, and every conversation that
`docs sync --past` reads, is read one conversation at a time, and its pictures are
asked for right after that reading, before the next conversation is read.

Every attachment has a state, shown under its message on the conversation page, on the
*Documents* page, by `messages show` and by `docs check`:

| State | Meaning | What to do |
|-------|---------|------------|
| `stored` | Saved, encrypted. | Nothing. |
| `duplicate` | The same file is already stored, under another message or added by hand. | Nothing. |
| `pending` | Waiting for the next sync; a failed try is repeated a few times. | Nothing. |
| `skipped` | Known, but the stay is outside the days the sync covers. | `docs sync --reservation`, the button on the conversation page, or `docs sync --past`. |
| `missed` | The download failed; the reason is kept and shown. As long as the sync reads its conversation, the picture is tried again at the next runs, five tries in all; a link that is refused uses two of them in one run, the second with the link of a new reading. | `docs sync --retry-missed`, *Try all of them again* on the *Documents* page, or the button on the conversation page. |
| `dismissed` | Missed, and you said it is dealt with. | Nothing; asking for that conversation's pictures tries it again. |
| `ignored` | A video, or a file over 50 MB. Only pictures and PDF files up to that size are kept; the reason is shown. | Look at it on the booking platform. |
| `purged` | Deleted with the documents of the stay. | Nothing. |

When several messages of a stay carried the same file, one of them is `stored` and the
others are `duplicate`. A database written by an earlier version could show such a file
with duplicates only: the first start after the update makes one of them `stored`,
without downloading anything.

What comes back is checked before it is stored: a web page, an error message or plain
text in place of a picture counts as a failed download with the reason "the link has
probably expired or needs a login", not as a document. Links are followed only to
public `https` addresses. Before a link, or a redirect it answers with, is followed,
its host name is looked up: a link that leads to an address of your own network is
refused, and so is an address written in a short or hexadecimal form. The credentials
of the channel manager are never sent to another host. A file over 50 MB is not kept:
reading stops at that size, the attachment is listed as `ignored` with that reason, and
it is not asked for again. Phone pictures in HEIC or TIFF format are stored as they
came and shown in the browser as a JPEG made on the fly. A video is listed and not
downloaded where the platform says that it is one (Hospitable does); one that arrives
without that is stored like any file and offered as a download.

**When a picture stays missing.** `rentalkit docs check --try 5` reads the
conversations of five missing ones again, tries the links it gets, stores nothing, and
prints what the platform answered. It also opens every stored document once: one that
cannot be read is named by its id, with what can be done about it. The report holds
ids, counts, host names and reasons only, never a name, a message text, a whole link or
a token, so it is safe to pass on when you ask for help: where the platform answered
with an error, the report gives the HTTP status and not the platform's own words. A
picture that waits with the reason "the platform allows two readings of a conversation
a minute" has nothing wrong with it: two commands ran close together, no try is used
up, and the next run fetches it. If the platform no longer hands the file out, or only
in a form that needs its own login, no tool can download it: save it from the booking
site yourself and store it with `docs add` (web: *Guests* > a reservation > Upload; a
file of up to 25 MB), then put the entry aside with `docs dismiss` or *Dealt with* on
the *Documents* page. That is also the way in when the backend does not deliver
attachments at all or a guest sends the document by mail. A guest can also take a
message back on the booking site; its picture is then gone from the conversation.

With Beds24, its documentation says a picture from Airbnb stays available for an hour
and that *Reload messages* in the Beds24 control panel fetches it again: press that
for the booking, then download the conversation's pictures here within the hour.

With Hostex, the identity pictures a guest uploads through the Hostex check-in guide, and
those filed under a guest there, come with the reservation. They are listed as one entry
at the top of the stay's conversation ("Identity documents uploaded through the Hostex
check-in guide.") and are downloaded and filed like a picture sent in a message.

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

The scheduled sync reads each new document once; what is read from a file that belongs
to two stays is filed under both. Reading takes seconds for each document, so one run
spends about two minutes on it at most, the newest stays first, and the next run goes
on from there. `rentalkit sync --all` and *Sync now* say in a note how many documents
are still to be read, and the *Guests* page shows the number on its button *Read N new
document(s)*; a press of that button reads for the same two minutes. `rentalkit guests
scan` reads all of them in one go and prints a line after every ten. Reading happens on
your machine with the local `tesseract` program: no image and no text leaves it, and no
decrypted copy is written to disk.

With `retention_days` set, the sync, that button and `rentalkit guests scan` without
`--reservation` do not read the documents of a stay that ended longer ago than that,
such as the pictures of earlier stays that were fetched only now; the download button
on the conversation page of such a stay stores its pictures without reading them. The
guest data of such a stay is erased, so a reading could not tell the people in the
picture from those already counted and would register them a second time. `rentalkit
guests scan` says how many documents it left out for that reason. `rentalkit guests scan
--reservation HMXXXXXXXX`, or *Read these documents again* on the page of the stay,
reads them when you ask for it.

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
  For the same reason a guest you typed in yourself is not proposed again when a
  document with that date of birth is read later: your entry stays as it is.

Every reading is a **proposal**. It shows as "to review" until you compare it with the
picture and mark it as checked (web: *Save as checked* or *mark as checked*; CLI:
`guests edit` or `guests confirm`). Per-guest export files leave a stay out until every
guest is registered and checked.

Origins, for statistics: a guest counts under the nationality; a guest from
`home_country` counts under the residence region you type (`--region`). When nobody is
registered for a stay, the booking's country is used for everybody and the count is
shown as assumed. Beds24 and Hostex give a booking's country: with Hospitable and Smoobu
such a stay is left out until a guest or a head count is registered. When
`home_country` is empty in the config, the *Guests* page and `guests list` use the
country the installed export profiles are written for, if they agree on one, so they
ask for the residence region the export will need; the export files do the same.

The guest register lives on the machine where it was typed. Make the export files on
the machine that holds it, usually the always-on one.

### Export files

Authorities ask for files in their own formats: a statistics office wants arrivals by
origin, a registration portal wants one line per guest. rentalkit has no such format
built in. A **profile**, a small TOML file in `exports_dir`, describes one; code tables
are CSV files next to it. Nothing is sent: the file is written for you to upload.

**Do you have to write a profile?** Only for a file format nobody has described yet. A
profile somebody already wrote comes as a bundle: a zip file, or a folder, holding the
profiles (`.toml`) and their code tables (`.csv`). You install it and fill in what is
yours:

```sh
rentalkit export install ~/Downloads/profiles.zip     # a zip file or a folder; everything is checked first
rentalkit export install docs/examples/exports        # the two examples with invented codes
rentalkit export list                                 # what is installed, and what a profile still needs
rentalkit export set statistics-example property_code EXAMPLE-0002    # a value that is yours
```

In the web interface this is the *Exports* page: *Install profiles* takes the zip file
(or the `.toml` and `.csv` files), and a box appears for every value a profile still
needs from you, such as the code an office gave your property. While such a value is
empty the profile writes no file and says which value is missing.

Each profile has its own form on that page. A monthly profile asks for a month and is
filled in with the last complete month at the property; a daily one asks for a day and
is filled in with today. The boxes "correction" and "group" appear only for a profile
that can use them. The page and `rentalkit export list` also say when a file was last
written from each profile and for which period, for example
`last written: 2027-03, on 2027-04-02, 12 records`. This is read from the audit log of
the machine you are on: a file made on another machine is not known here.

If a code table is not next to its profile, the page and `export list` say "code table
X is missing: install the bundle again, or copy the file next to the profile", and that
profile writes no file until the table is back. A file in the exports folder that is
not a usable profile is listed with the reason below the good ones, which keep working.
Names that start with a dot are ignored.

Installing again is safe. Code tables are refreshed; a zip file or a folder that holds
only code tables does just that. A profile you already have is left as it is; with
`--replace` (web: "replace profiles I already have") it is overwritten and the values
you had filled in are carried over, also from a profile that no longer loads. The
install then names every value that kept what you had where the bundle has another
value (take the bundle's if you never set it yourself), every value it could not carry
over, which you set again, and every value the new profile no longer has: if it asks
for the same thing under another name, you set it there.

Code tables lie next to each other in the exports folder, so a table of a bundle takes
the place of an installed table with the same file name, whoever reads it. The install
names the installed profiles outside the bundle that read the new table. It is refused,
and nothing is written, when one of them cannot use the new table, or when a profile
that you keep in your own version cannot. When an install has more to say than the
*Exports* page can show, the page cuts a long list of names short and says how many
more there are, and it says how many notices it left out. For a bundle that large,
install with `rentalkit export install`, which prints everything.

When the exports folder cannot be used (it belongs to another user, the disk is
read-only), installing and saving a value say what could not be read or written and
why, and leave no half-written file behind. A bundle that cannot be read is refused in
the same way. An install that stops in the middle says how many files it had written;
installing again finishes it.

Then, each time a file is due:

1. **Get the guests of those stays into the [guest register](#guest-register)**: read
   from their documents and checked, typed in, or, for statistics, as a head count
   (`rentalkit guests add HMXXXXXXXX --nationality DE --count 2`).
   `rentalkit guests list --month 2027-03` shows what is still missing. When nobody is
   registered for any arrival of the period, the check page says so. For a statistics
   file a head count is enough: *Guests* > the reservation > *Add a guest* > the
   nationality and how many. `export run` names the command for it when such a file
   leaves out a stay with nobody registered.
2. **Write the file**: *Exports* > the profile > the month or the day > *Check* >
   *Download*, or:

   ```sh
   rentalkit export run statistics-example --month 2027-03      # one record per origin group
   rentalkit export run register-example --date 2027-03-10      # one line per guest of that day
   rentalkit export run register-example --reservation HMXXXXXXXX [--group]
   rentalkit export run statistics-example --month 2027-03 --replace     # a correction
   ```

   Without `--month`, `export run` takes the month that is still running for a monthly
   profile. Whatever comes of it (a file, nothing to export, stays that are not ready),
   it names that month and prints the command for last month. A daily profile without
   `--date` takes today. On the check page, a month with nothing to export offers the
   month before in one click. `export run` prints the full path of the file it wrote.
   Without `--out` the file is written in the folder you run the command from; write a
   per-guest file outside the checkout, for example
   `--out ~/Documents/guests_2027-03-10.txt`. In a checkout of this repository git
   ignores export files at its top and in `docs/examples/exports`; do not count on it
   in other folders.

3. **Upload it yourself** to the office or the portal. A profile can say what to do
   with the file in an optional `instructions` text: where it is uploaded, by when,
   what comes back. It is shown under the profile on the *Exports* page, next to
   *Download* and after `export run`, as plain text and never as a link. Without it you
   read: "Your browser saved the file, usually in Downloads. Upload it on the site of
   the office that asked for it: rentalkit sends nothing."

A reservation whose data is incomplete is named with the reason and no file is written,
unless you pass `--partial`. A stay with more guests registered than booked is written
with all of them, and the check page and `export run` name it: check that nobody is
there twice, for example as a head count and again from a document; a baby, whom a
booking does not count, is fine. A per-guest file holds personal data: it is written
readable by you only; delete it once it is uploaded.

The home country of a file is the profile's `home_country`. A profile that names none
uses the config's, and when that is empty too, the country the installed profiles agree
on: the one the *Guests* page and `guests list` use, so the file counts what they show.

**Writing a profile.** The two examples under
[`docs/examples/exports`](docs/examples/exports) are the reference: copy one, rename
it, and change field names, widths, date formats and codes to what your authority
publishes. A profile in short:

```toml
description = "Arrivals by origin"
records = "origin"            # origin: one record per group of guests with the same origin
                              # guest:  one record per guest (personal data)
format = "json"               # json | csv | fixed (fixed-width text)
period = "month"              # what one file usually covers: month | day
home_country = "FR"           # optional: the country this profile is for (else the config's)
filename = "arrivals_{period}.json"
instructions = "Upload the file on the site of the office by the 5th."   # optional: what to do with the file; shown as plain text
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

A wrong profile is refused with the reason when it is loaded. A profile describes a
file and can do nothing else: `filename` is a file name that may hold `{period}` and
nothing more (no folder, no leading dot) and ends in `.json`, `.csv` or `.txt`;
`encoding` is the name of a text encoding such as `utf-8` or `latin-1`; a `delimiter`
is one character; a `width` is at most 10000; a table `keys` pattern only names
columns, as in `{name} {district}`; `instructions` is plain text of at most 2000
characters; `description` is one line, and it and the names of values, fields, tables
and table files are at most 200 characters without control characters. A profile file
is at most 1 MB, a code table at most 500,000 rows, and the tables of one profile at
most 1,000,000 rows together (a file read under two table names counts twice). One
install reads at most 5,000,000 rows of code tables to check a bundle, counted once for
each profile that reads them; a bundle that needs more is installed in parts. The
profiles of the exports folder are listed up to 5 MB together, in the order of their
names; past that the list says how many files it did not read. Check a new profile
against made-up guests before you use it for real, and keep profiles that say where
your property is out of public places.

### Knowledge base

Guests ask the same questions. Every guest message that got a reply from you becomes a
question/answer pair, built on your machine from the threads already stored.

```sh
rentalkit kb build --history 365     # first read the conversations of the stays of the last year
rentalkit kb build                   # count what is stored; with an embeddings model, index the new answers
rentalkit kb search "is there parking nearby?" [--limit 5]
rentalkit kb topics [--min-count 2] [--limit 15]      # what is asked most, with your latest answer
rentalkit kb topics --out faq-draft.md                # a starting point for house_info.md
```

`--history` reads the conversations of the stays that have not ended before that many
days ago, and of the bookings up to two years ahead, as every sync does; how far back it
really reaches depends on what the channel manager still holds. Of the stays that ended more than 60 days ago it reads the text only: their
attachments are not downloaded with it. `rentalkit docs sync --reservation <code>`, or
the button on the conversation page, fetches those of one stay.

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

One other thing can go to this model, and only when you write it in the config file:
with `reader = "assistant"` under `[cleaning]`, a picture of the cleaner's statement
that you hand in to be read (see [Cleaning statement](#cleaning-statement), which says
what is sent). Without that line no picture goes to a model, whatever the provider.
`rentalkit assistant status` shows which of the two it is.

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
`payment`, `other`), then a `total` row per reservation. `payout` is what the platform
pays you and `payment` is money received against the charges: the total leaves both
out. A reservation whose invoice cannot be read from the platform gets one
`unavailable` row with an empty amount and no total (in JSON: `"total": null` and an
`"unavailable"` text), and the export goes on with the others.

### Ledger

```sh
rentalkit ledger [--year 2026 | --month 2026-08 | --from 2026-01-01 --to 2026-06-30]
                 [--by arrival|departure] [--out ledger.csv] [--no-names] [--refresh]
                 [--all-cleaning] [--json]
```

One row for each confirmed stay of a period: its income, its guests, its documents and
what the cleaner charged for it, with a total for each month and for the period. Without
a period it is the current year at the property. `--by` says which date decides the
period and the month a stay falls in: its arrival (the default) or its departure.
Everything is read from the local database, so run `rentalkit sync --all` first. A
period without a stay gives one sentence. `--year` with `--month`, `--from` without
`--to` and `--out` with `--json` are refused in one line.

To reconcile the ledger against Airbnb transfers, download an English **paid earnings**
CSV from Airbnb and set `airbnb_earnings_csv = "~/Downloads/airbnb.csv"` at the top level
of the config. The ledger reads the file on each view or export. It checks each transfer
against its itemized transactions and uses their signed amounts, including tax withholding,
to calculate the payout of matching bookings in the same currency. The remarks show which
payouts came from the statement and the amount withheld. Other stays keep the amounts
available from their channel manager. The ledger still groups stays by arrival or departure.

**What a row holds.**

| Column | Where it comes from |
|--------|---------------------|
| `code` | The Airbnb confirmation code, or `<backend>:<id>` for a booking without one. |
| `channel`, `arrival`, `departure`, `nights` | The reservation. |
| `guest_name` | The booking's name, as the reservation list shows it. |
| `country` | The guest's country, where the platform gives it. |
| `adults`, `children`, `infants`, `guests` | The reservation. `guests` is adults plus children. |
| `registered` | How many guests are in the guest register for the stay. |
| `documents` | How many documents are on file for the stay. |
| `guest_paid` | What the guest paid in total, where Hospitable's listing names it. Blank with Beds24, Hostex and Smoobu. |
| `accommodation`, `cleaning_fee`, `other`, `taxes`, `platform_fee` | The sums of the stay's money lines of the kinds `accommodation`, `cleaning`, `other`, `tax` and `host_fee` (see [Invoices](#invoices)), with their signs. |
| `payout` | The amount from the Airbnb paid earnings CSV for a matching booking, otherwise the `payout` line. Where neither supplies an amount, the row shows the sum of the charge lines with the remark "payout worked out from the lines". |
| `cleaning_cost` | What the cleaner charged for the stay (see below). |
| `left` | `payout` minus `cleaning_cost`, when both are known. |
| `currency` | Of the money lines, else of the reservation. |
| `remarks` | Why a number is missing, and what else is to be said about the stay. |

The ledger shows nothing from a document or from the guest register beyond those two
counts.

**A blank is not a zero.** A number that is not known is left blank: an empty cell in
the CSV file, `null` in JSON, a dash in the terminal and on the page. A stay without
stored money lines has blank money columns and the remark "money not read yet", and a
column with no money line of its kind is blank as well. Every total says how many rows
it covers ("payout: 12 of 14 stays"). Amounts of different currencies are never added:
a period with two currencies has two totals.

**Cancelled bookings** are not listed, with one exception: a cancelled booking for which
a payout that is not zero is stored. It is listed after the confirmed stays of its
month with the remark "cancelled, paid out", and counts in the money totals but not in
the stays, nights and guests. Where the platform's listing carries the money (Hospitable),
a sync replaces the lines of a booking that was cancelled with what the listing says
after the cancellation, so a payout that was taken back does not stay in the ledger.
With another backend the lines are the ones read while the booking was confirmed. Either
way, check with the platform that the payout was not taken back.

**Where the money lines come from.** Hospitable's reservation listing carries the money
of each stay, so a sync stores the lines of the confirmed stays it lists with no
further request. The first time the ledger is read with Hospitable after an update, the
confirmed stays stored before get their lines from the reservation data that is in the
database already, again with no request. Hostex's listing carries the rate details of
each stay and is read the same way. With Beds24 and Smoobu the money of a stay
takes one request for each stay and is read only when you ask:
`rentalkit ledger --refresh` asks the platform for the confirmed stays of the period
that have no money lines, at most 50 stays in one run. It says how many it read, names
by their codes the stays that could not be read, and says how many are left: run it
again for those. One stay that fails does not stop the others. A stay for which the
platform had no money lines is named, gets the remark "the platform gave no money lines
when it was asked" and is not asked about again by `--refresh`;
`rentalkit invoices export` reads every stay of a period again. A backend that gives no
invoice data refuses `--refresh` in one line.

**The cleaning cost.** The lines of the stored cleaner's statements go to the stays
the way the [cleaning check](#cleaning-statement) puts them: the cleaning after a stay,
a second cleaning, a cleaning during it. The cost of a stay is the sum of its lines. A
stay that ended in a month whose statement is stored, and that no line belongs to, has a
blank cost and the remark "no cleaning on the statement of 2026-08": the ledger never
decides that a cleaning cost nothing. Where the statement of that month is not stored
the remark is "cleaning statement of 2026-08 not stored yet", and for a stay that has
not ended "not ended yet". Lines of a statement in another currency than the stay's
money are not counted for it, and the row says so. Statement lines that belong to no
stay are shown with the total of their month and of the period, and are taken off what
is left only with `--all-cleaning`. As long as no statement is stored at all, the
cleaning cost and what is left are not shown in the terminal and on the page, and are
empty in the file.

**The file.** `--out ledger.csv` writes one row for each stay and no total row, readable
by you only (mode `0600`), under this header:

```
code,channel,arrival,departure,nights,guest_name,country,adults,children,infants,guests,registered,documents,guest_paid,accommodation,cleaning_fee,other,taxes,platform_fee,payout,cleaning_cost,left,currency,remarks
```

Dates are written as `2026-08-01` and amounts with a dot. A name or a remark that a
spreadsheet would take for a formula gets an apostrophe in front. `--no-names` leaves
the guest's name out of the table, of the file (the header is then the same without
`guest_name`) and of the JSON: for a file that is handed to somebody else. `--json`
prints the rows, the totals of the months and of the period and the notes as JSON.
Writing the file, and downloading it from the page, is recorded in the audit log with
the period, the number of rows and whether the names were in it.

### Cleaning statement

Once a month the cleaner hands in a statement: the days of cleaning and the fee for
each. The check compares it with the stays: one cleaning after each stay, at the fee
agreed for the number of guests.

```sh
rentalkit cleaning read statement.jpg --out november.csv    # a picture or a PDF into lines
rentalkit cleaning import november.csv [--month 2026-11] [--replace]
rentalkit cleaning check [--month 2026-11] [--csv check.csv]
rentalkit cleaning list
rentalkit cleaning show --month 2026-11     # the stored lines as CSV, to correct them
rentalkit cleaning remove --month 2026-11
rentalkit cleaning fees                     # the agreed fee in words and for 1 to 8 guests
```

**The lines.** One for each cleaning: the date, the amount, and if you like the number
of guests the statement gives and a note. As CSV text the cells are separated by a
comma, a semicolon, a tab or `|`. A header is optional (`date`, `amount`, `guests`,
`note`, or the words for them in Italian, German, French or Spanish); a column the tool
does not use, such as `hours`, is left out with a notice. When the header names more than
one column for an amount, the one called `total` is taken as what a cleaning costs, with
a notice; without such a column the file is refused, because nothing says which amount
to compare. Lines before the first line with a number, such as a title, are left out
with a notice. A row that begins with `total` is the statement's own total: the check
says whether the lines add up to it, which catches a line lost on the way. The example
[`docs/examples/cleaning/statement-example.csv`](docs/examples/cleaning/statement-example.csv):

```csv
date,amount,guests,note
2026-11-03,50.00,2,
2026-11-08,60.00,3,
2026-11-14,50.00,2,
2026-11-19,70.00,4,
2026-11-24,50.00,,after a late checkout
2026-11-29,50.00,2,
total,330.00,,
```

The file is text in UTF-8, which a spreadsheet writes as "CSV UTF-8". Its plain "CSV"
(Windows-1252) is read as well, with a notice, because a letter with an accent in a note
may come out wrong; so is its "Unicode text" (UTF-16). A workbook (`.xlsx`, `.xls`,
`.ods`) is refused with what to do: save the sheet as CSV, or paste its lines.

Dates are read as `2026-11-03`, `03/11/2026`, `03.11.2026` or `3/11`; amounts as `50`,
`50,00`, `€ 50.00` or `1.050,00`. `03/11/2026` is the 3rd of November unless
`day_first = false`. A date without a year is put next to the month you give with
`--month`; without a month it is the latest such day that is not after today, and the
month of the statement is the one most of its lines fall in. When that puts the lines
more than 300 days back, a notice says which month they were read as and asks you to
give the month. A date more than 45 days from that month is refused, with the question
whether day and month were swapped. A month you give in which none of the lines falls
is refused as well, and when most of them fall outside it a notice says so. One row
that cannot be read and nothing is stored: the error names the first ten such rows and
counts the rest.

An amount is never guessed. A letter among the digits (`6O`) is refused, as is a line
longer than 500 characters. A point or a comma before exactly three digits is the
separator of thousands, so `30.500` is 30500.00: a notice names the first amount read
that way, in case 30.50 was meant. In a file whose cells are separated by commas, an
amount written with a decimal comma (`62,50`) falls into two cells; where the lines look
like that, a notice asks for semicolons between the cells.

A sheet written by hand often looks like this, and is taken as it stands: a day, the
amount as a fixed part plus a part for the guests, and under the lines the total with
its result.

```
3/11 - 60+15
8/11 - 60+30
14/11 - 60+15
---------
180+60 = 240 €
```

The amount of such a line is the sum. Its parts are kept, shown next to it
(`75.00 (60+15)`) and written back by `cleaning show`. Such a line may also give the
guests, next to a word for them, and a note: `3/11 - 75 - 2 guests - late checkout`. A
line in which more than one number could be the amount, like `3/11 75 2`, is refused,
and the error says how to write it. So is a line with a number on either side of the
word for the guests when either could be their number (`3/11 50 pers 2`), and a sum
written with a result it does not add up to (`3/11 60+15 = 80`).

**A picture.** `cleaning read` reads a photo, a screenshot or a PDF and prints the lines
as CSV or writes them to the file named by `--out`, which is never written over.
Nothing is stored at that step: a reading can miss a line or mistake a digit, so check
every line against the picture, correct the file and then import it. Text that gave no
line is listed. A picture handed to `cleaning import` is not imported: the command
tells you to read it first. A picture of more than 50 million pixels is refused with its
size, whatever the size of its file; a JPEG that large is read at a half, a quarter or an
eighth of it instead.

Who reads the picture is the setting `reader` under `[cleaning]`:

| `reader` | Who reads the picture | What leaves this machine |
|----------|-----------------------|--------------------------|
| `ocr` (default) | The text recogniser that reads the guest documents (the `ocr` extra and `tesseract`, see [Guest register](#guest-register)). | Nothing. |
| `assistant` with `provider = "local"` | The model of your own model server, at `base_url` under `[assistant]`. | A request to that server, and nothing beyond it. |
| `assistant` with `provider = "anthropic"` | Claude. | A request to Anthropic, outside your network. |
| `assistant` with `provider = "off"` | Nobody: the picture is refused, and the error names the two settings. | Nothing. |

With `ocr`, printed sheets are read well; handwriting, also neat handwriting, often is
not, and then typing the few lines is quicker. A line in which more than one number
could be the amount is pointed out: the reading takes the last one.

With `assistant` the sheet is read by the model of the [reply assistant](#reply-assistant).
It is meant for the sheets the recogniser reads badly, handwritten ones above all; how
well it reads depends on the model. It is your choice, made in the config file, and
off until you write the line:

```toml
[cleaning]
reader = "assistant"          # a picture of a statement goes to the model below

[assistant]
provider = "local"            # or "anthropic": then it goes to Anthropic
model = "llama3.2-vision"     # local: a model of your server that reads pictures
```

Next to the name of the model and the technical settings of a request, it holds two
things and no more:

- **The picture**, made ready on this machine first: turned upright, scaled down until
  its longer side is at most 2000 pixels, and written again as a JPEG that holds the
  pixels alone, so the place, the time and the device that a phone writes into a photo
  are not in it. Of a PDF the first page is sent. What is written on the sheet goes as
  it is, a name or an address on it included.
- **The instructions for reading it**, the same for every picture, with how your sheets
  write a date (`day_first`) and the month you gave (with `--month`, or in the form of
  the page), or today's date without one.

No stay, no guest, no agreed fee and no file name is in it. The picture goes out in one
request, which is not sent again when the service fails or does not answer: the error
says so, and you run the command again. The log gets the provider and the size of what
was sent, and nothing of what the request or the answer holds, also when the variable
`ANTHROPIC_LOG` of the SDK asks for more.
`cleaning read` prints where the picture goes before it sends it, and the *Cleaning*
page says it above the button *Read the file*. With `provider = "anthropic"`, what
Anthropic keeps of a request is a matter of its terms, not of this tool. No other
picture can be sent to a model: guest documents have no way to it.

The answer of the model is taken as data. Rows that read as lines of a statement
become the proposal; whatever else it wrote is listed as not understood, and nothing a
sheet or an answer says is carried out. A model can also write a line the sheet does
not have, so the lines are checked against the picture all the same. To make the
picture ready this reader needs the `ocr` extra (`tesseract` is not needed); a local
model must be one that reads pictures; Claude needs the `assistant` extra and the key
of `rentalkit assistant setup`. Without that key stored no picture is sent, whatever
other credentials for Anthropic the machine holds.

**How a line finds its stay.** Only confirmed reservations count.

1. A day strictly inside a stay is a cleaning *during a stay*: it has no expected fee.
2. Otherwise the line belongs to the stay that ended last, on that day or before it,
   at most 62 days earlier. A cleaning on the day the next guests arrive belongs to
   the stay that left.
3. A second line after the same stay is a *second cleaning*, with no expected fee. It
   is not handed on to an older stay.
4. With no such stay the line has *no stay*.

The lines of the statements before and after take part, so a cleaning on the 1st for a
stay that ended on the 30th is found whichever month you look at. Two stored stays with
the same arrival and departure, of which at least one has no code of the platform, are
one booking that was read through two backends: it counts once, and a note names the two.

**The fee.** What was agreed, under `[cleaning]` in the config file, in one of three
forms. A fee up to a number of guests and an amount for each guest beyond them:

```toml
[cleaning]
base = 50
included_guests = 2
per_extra_guest = 10
```

A fixed part plus an amount for every guest, as on the sheet above (60 plus 15 for
each guest):

```toml
[cleaning]
base = 60
included_guests = 0
per_extra_guest = 15
```

Or a fee for each size of party, "up to 2 guests", "up to 4 guests", with
`per_extra_guest` for each guest beyond the largest:

```toml
[cleaning.by_guests]
2 = 50
4 = 60
```

`counts` says whose number sets the fee: `departing`, the guests who left (the
default), or `arriving`, the next to arrive. The number is adults plus children, and
infants too with `infants = true`. A difference of up to `tolerance` is not reported.
Without a rule the statement is still checked: each line is compared with the fee
charged most often for the same number of guests in the stored statements, which takes
three lines with that number.

**What the check shows.** For each line the stay that left and the next to arrive,
each with its number of guests, the expected fee, the difference, and a status: `ok`,
`differs`, `guests differ` (the statement gives another number of guests than the
booking and the amount is as expected), `not compared` (nothing to compare with),
`second cleaning`, `during a stay`, `no stay`. A differing amount that is the fee for
another number of guests says so: "110.00 is the fee for 4 guests; the booking has 3".
When lines differ and the other setting of `counts` would make more of them fit, the
check says that too; it never changes the setting. Then the stays that ended in the
month and have no line, with the fee the rule gives (one that ended in the last three
days may be on the next statement), and the totals in sentences: what all lines charge;
for the lines with an expected fee what they charge, what was expected, how many of
them differ and in which direction, so that two lines that cancel out are not called
"no difference"; what the lines without an expected fee and the stays without a line
come to; how many lines and stays belong to a neighbouring month; and whether the lines
add up to the statement's own total.

`--csv` writes the check to a file for a spreadsheet, readable by you only: the lines
with their stays, the stays without a line, the two totals, the statement's own total
with its difference, and as rows named `note` the sentences the check ends with. A file
that exists is not written over. On the screen the table needs about 150 columns, more
when the statement gives guests or notes; on a narrower console the same is printed line
by line in words, so that no day and no amount is ever cut. On the *Cleaning* page,
*Edit* puts the stored lines of a month back into the text box, to be corrected and
saved in their place.

**What it cannot know.** Whether a cleaning took place, and how many people really
stayed: the number is the one of the booking. Whether an extra cleaning or a higher fee
was agreed for one stay: a second cleaning and a cleaning during a stay are shown
without an expected fee, for you to judge. And a stay that is not in the local cache:
run `rentalkit sync --all` first.

### Stays calendar

The confirmed stays as a calendar (an `.ics` address) that another program reads: a
thermostat that warms the house before guests arrive and lets it cool while it stands
empty, for instance.

```sh
uv run rentalkit web feed          # the address; the first time it makes its key
uv run rentalkit web feed --new    # a new key: the old address stops working
uv run rentalkit web feed --off    # no address opens it any more
```

The command prints a path such as `/feed/stays.ics?key=...`; put it after the address of
the web interface, `http://<host>:8765/feed/stays.ics?key=...`. It is read without the
login of the web interface, so that a program can fetch it, and only with its key.

- It holds the confirmed stays from a week back to a year ahead. A request, a cancelled
  stay and a blocked night are not in it.
- Each stay runs from `check_in` on its arrival day to `check_out` on its departure day,
  at the property (`[feed]` and `property_timezone` in the config). Two stays on the same
  day do not overlap: one ends at check-out, the next begins at check-in.
- Of a stay it says only "Booked · 4 guests" (infants not counted): no name, no booking
  code, no price.
- It is read from the stays stored here, so it is as fresh as the last sync
  (`--sync-every` of `web serve`).

Whoever has the address can read when the house is let and to how many. Keep it like a
password, and give it only to a program on your own network or Tailscale.

**Home Assistant.** Add the *Remote Calendar* integration with that address: it becomes
a calendar entity whose events are the stays. An automation can then use its calendar
trigger with an offset (start the heating 24 hours before an event begins, lower it when
an event ends), or ask for the events of the next hours with the action
`calendar.get_events`. The integration reads the address on its own only now and then:
an automation that runs `homeassistant.update_entity` on the calendar every 15 minutes
keeps it close to the last sync. Bookings that are not in the channel manager (an
exchange, your own stay) are not in the calendar: give the automation a switch for them.

### Everything at once

```sh
rentalkit sync --all [--days 30] [--ahead 730]
```

Reservations (12 months back, 24 months ahead), messages, documents, reading the new
documents into the guest register, and the retention purge when `retention_days > 0`.
Conversations are read for the stays that touch the days from `--days` ago to `--ahead`
days from now (see [Messages](#messages)). It prints counts and ids only, so its log
holds no guest data. Reading new documents for guest data takes about two minutes of a
run at most; a note says how many are left for the next run. A document that cannot be
read is a note, not an error, and the outcome of a run is recorded whatever goes wrong
in it. What a run says when something
could not be read is described under
[Running it on an always-on machine](#running-it-on-an-always-on-machine).

## Web interface

```sh
uv run rentalkit web set-password                    # at least 10 characters
uv run rentalkit web serve                           # http://127.0.0.1:8765
uv run rentalkit web serve --host 0.0.0.0 --sync-every 20
```

FastAPI with server-rendered pages:

| Page | What you do there |
|------|-------------------|
| Overview | Stays in house, next arrivals with their register status, unread threads, missed and waiting attachments, the nights taken in the next six weeks, last sync and why it failed when it did, *Sync now*. The version that runs and, with the updater next to the container, *Update now*. |
| Reservations | The list, filtered. Each stay has three buttons, *Messages*, *Documents* and *Guests*, with how many messages and documents are stored and how many guests are registered; the *Messages* button is marked when a guest message is unread. |
| Calendar | Month by month (one to twelve months, from any month): every night reserved, blocked, open with its price, or not read; the name of the stay where it begins; per month the nights in each state, how much of it is taken, the arrivals and their guests, and the table of its stays. Reserved nights come from the stays stored here; the others are read from the platform when the page is shown, and a page that cannot read them says why. Open and blocked days lead to *Open & block dates*; open nights no stay fits in because of the minimum stay are marked. *Open & block dates*: a month to choose the nights on (reserved nights grey), the nights that cannot be booked with the reason; blocking nights and opening them again (preview, then the confirmation). |
| Messages | Inbox and threads; what became of each attachment and a button to download the ones not stored; similar past questions; *Suggest a reply*; preview, then send; a reply that is still being delivered, or that the conversation never showed. |
| Guests | Per month: booked, registered, to review. Per reservation: check, edit, add, upload a document, read again. |
| Exports | Install a profile bundle, fill in the values that are yours; each profile has its own form with the month or the day filled in; check what would be left out, download. |
| Knowledge | Search past questions; the most frequent ones. |
| Report | The monthly report. |
| Prices | Upload a CSV, see how it was read and the diff, type the confirmation. The saved periods: name them, remove them from the calendar (preview, then the confirmation), forget them; take over the periods of a file; the file for another span as a download; what the calendar holds, and its other prices saved as periods. *Price history*: what each month and each saved period costs now and cost at first, the changes, *Record the calendar now*, the prices of an earlier day as a price file, every version as CSV. |
| Documents | The stored documents; view one; the attachments that could not be downloaded, with the reason, *Try all of them again* and *Dealt with*; *Fetch the pictures of earlier stays*. |
| Ledger | One year or one month: the stays with guests registered and booked, documents, payout, cleaning cost and what is left, a total for each month, the totals of the period; *Download CSV*; *Read the money of N stays* for the stays without money lines. |
| Invoices | Export. |
| Cleaning | The agreed fee in words; the lines of a month typed, pasted or read from a file or a picture into the text box, looked over and saved; who reads a picture and where it goes for that; the stored statements; a stored statement put back into the text box to be corrected; the check of a month and its download as CSV. |
| Backend | Capabilities and credential status. |

The pages of one stay (its conversation, its guests and documents, its money) share a
head with the stay's dates and three tabs, so you move between them without going back to
a list.

The tab *Money* of a stay shows what the guest paid and what is left for you, each with
its parts, and what is left for each night. With Hospitable both sides come from the
financials its reservation listing carries: for you the accommodation with the price of
each night, the guest fees, discounts, host fees, adjustments and taxes, down to the net
revenue; for the guest the accommodation, fees, discounts, adjustments and taxes, down to
the total price. With the other backends the platform does not say what the guest was
charged: the page shows your side from the money lines stored for the stay (see
[Ledger](#ledger)), grouped by their kind, with the payout the platform names or, where
it names none, what the lines add up to. The page shows what was stored at the last sync
and asks nothing of the platform; a stay without stored money says how to read it.
On a laptop the places stand in a sidebar; on a phone the four daily ones stand in a bar
at the bottom and the rest under *More*. Light and dark follow the device.

There is no JavaScript and no external asset. One password, a signed session cookie, a
CSRF token on every form, a strict content security policy, and lockout after five wrong
passwords. Credentials for the channel manager and the Anthropic key are never entered
in the browser, only with `rentalkit auth setup` and `rentalkit assistant setup`.

It speaks plain HTTP, so use it on localhost, on your home network or over a private
VPN such as Tailscale. **Do not expose it to the internet.**

## Running it on an always-on machine

A picture a guest sends may be handed out for a limited time only (Beds24's
documentation says Airbnb keeps an attachment available for about an hour), so the sync
should run every 20 minutes on a machine that does not sleep. Where the channel manager
gives a new link at every reading of the conversation, an older picture can still be
fetched later: `rentalkit docs sync --retry-missed`. Whether your channel manager does
that for old pictures is not yet known (see [spikes](#before-trusting-it-the-spikes));
until it is, do not count on it.

The scheduled sync reads the conversations of the stays that touch the days from 30
days ago to two years ahead, and every conversation that holds a reply of yours which
the platform has not shown yet (see [Messages](#messages)). Other days are set with
`--days` and `--ahead` of `sync --all`, or with `--sync-days` and `--sync-ahead` of
`web serve`, which also hold for *Sync now*.

A run says in one line each what it could not do:

- A conversation that could not be read is listed by its booking code with the
  reason: the HTTP status the platform answered with, or the kind of error when there
  was no usable answer. Nothing has to be done: the next run reads it again, and the
  line says so. Of a long list the first ten are named and the rest counted.
- A conversation the platform refuses by itself (HTTP 404, say, or HTTP 403 for that
  conversation alone) has its own line: the next run asks for it again. Refused a
  second time in a row, in a run that is handed other conversations, it is a note and
  no longer an error: the run names it with its booking code and the answer, and each
  run still asks for it. A run that is handed no conversation at all stays an error:
  nothing then shows that the refusals are about single conversations.
- When three conversations in a row get no answer, or still an error on the platform's
  side after several tries (HTTP 500 and up; with Smoobu only 502 to 504, because
  Smoobu answers a wrong request with a plain 500), one more is asked for, from the
  other end of the list. When that one gets no answer either, the run stops asking, so
  that it does not wait for every conversation in turn: the others are counted as not
  tried, and the run goes on with the pictures of the conversations it did read. When
  it answers, the platform is there and the reading goes on, so a few bookings next to
  each other whose conversations fail for good do not keep the others from being read.
  An answer that refuses one conversation by itself (HTTP 404, say, or HTTP 403 while
  other conversations are handed out) does not count at all. When the list of
  reservations that the conversations are chosen from gets no answer, no conversation
  is asked for in that run. When a run stops asking, a picture that waits for its
  conversation to be read again waits for the next run, and that does not count as a
  failed try.
- A run that is stopped by a rate limit or by a rejected token still counts the
  conversations and messages it had stored before that. After a rate limit the next
  run goes on by itself; a rejected token needs a new one, and the line names
  `rentalkit auth setup`.
- Attachments that could not be downloaded are named by message id, with the two
  commands for them: `rentalkit docs check` says why for each, and
  `rentalkit docs sync --retry-missed` tries them again.

The first error line of the last run is kept and shown on the *Overview* of the web
interface, under *Last sync*, until a run without errors. What stopped a run is its
first line, so a rejected token is seen there, not only in the log.
`rentalkit sync --all` ends with exit status 1 when a run had an error, not for a note.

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
for example `... kb build --history 365` or `... assistant setup`. A command runs in
`/data`, so a file it writes without a folder in its name, such as the file of
`... export run`, lands in `deploy/nas/data/` on the host; an export file can also be
downloaded from the *Exports* page. For a local model, `base_url` must be the address of
the machine that runs the model server as seen from the container, not `127.0.0.1`.

The container starts `rentalkit web serve` with the 20-minute sync and the days given
above: 30 days back, two years ahead. To have it read other days, give the service in
`docker-compose.yml` a `command:` line that holds the whole command with your options,
and run `docker compose up -d` again. For 60 days back:

```yaml
    command: ["rentalkit", "web", "serve", "--host", "0.0.0.0", "--port", "8765",
              "--sync-every", "20", "--sync-days", "60"]
```

A container has no OS keychain, so there the credentials live in `data/secrets.enc`,
encrypted with a key derived from `master.key` (mounted as a Docker secret). The file
alone is useless, but anyone with administrator access to the host can read both, so:

- keep the host patched and free of unknown software before guest documents live on it;
- reach it only from the local network or a private VPN, with no port forwarding;
- back up `data/` **and** `master.key`; without the key the documents cannot be decrypted.

The container runs as a non-root user with a read-only filesystem and no capabilities.

#### Updating the container

An update replaces the program only. The data folder and `master.key` are not touched:
the config, the database, the documents and the credentials stay as they are, and the
database is upgraded in place when the new container first opens it. Which commands
depends on where the image comes from.

Built on the host from a copy of the repository (`docker-compose.yml` of this folder):

```sh
git pull
cd deploy/nas
export RENTALKIT_REVISION=$(git rev-parse HEAD)      # shown on the Overview as the version
docker compose up -d --build
```

Pulled as a published image (`.github/workflows/docker-image.yml` builds one for
`linux/amd64` on every push to `main` and pushes it to the GitHub Container Registry):
by hand it is `docker compose pull` and `docker compose up -d`, or the same in a
container manager (QNAP Container Station, Portainer) by recreating the container with
the image pulled again. With the updater of the next section it is one button.

Wait for the *Publish RentalKit image* run of the commit to finish under *Actions* on
GitHub before updating, or the image is still the one before. If the package is
private, `docker login ghcr.io` comes first.

To see that the new version runs: the *Overview* shows the version (the first seven
characters of the commit), and a page that came with the update opens.

#### Update button

A container cannot replace itself, so the button needs a second, small container next
to rentalkit: an updater ([Watchtower](https://github.com/nicholas-fedor/watchtower),
the maintained fork) that pulls the image and starts rentalkit again from it.
`deploy/nas/docker-compose.image.yml` runs both. It is set up once, by hand; after that
an update is *Overview*, *Update now*.

In short, over SSH on the host, in the folder that holds the `data` folder and
`master.key`:

```sh
# first copy docker-compose.image.yml from deploy/nas/ of this repository into this folder
openssl rand -hex 32 > update.token && chmod 600 update.token   # the token the button and the updater share
docker rm -f rentalkit                                          # the old container; the data stays in the folder
export PUID=$(id -u) PGID=$(id -g)
docker compose -f docker-compose.image.yml pull
docker compose -f docker-compose.image.yml up -d
```

Then the *Overview* shows the running version and the button *Update now*. Press it
once: it should say "this is the newest image".

**The same, step by step:**

1. Find what the running container uses, so that the new one gets the same:

   ```sh
   docker inspect rentalkit --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'
   ```

   The line that ends in `/data` is the data folder; the one that ends in
   `rentalkit_master_key` is the key file.
2. In the folder that holds them (or anywhere, with the paths given in step 4), put
   `docker-compose.image.yml` from `deploy/nas/` of this repository.
3. Make the token the button and the updater share. It is a file, like the key:

   ```sh
   openssl rand -hex 32 > update.token && chmod 600 update.token
   ```

4. Stop the old container and start the two new ones. The old container is removed,
   not its data: that is in the folder.

   ```sh
   docker rm -f rentalkit
   export PUID=$(id -u) PGID=$(id -g)       # the owner of the data folder and the two files
   # only where they are not ./data, ./master.key and ./update.token of this folder:
   # export RENTALKIT_DATA=/path/to/data RENTALKIT_MASTER_KEY_PATH=/path/to/master.key
   docker compose -f docker-compose.image.yml pull
   docker compose -f docker-compose.image.yml up -d
   ```

5. Open `http://<host>:8765`: the *Overview* shows *Version* and the button *Update
   now*. Press it once: it should say "this is the newest image".

**From then on:** push to `main`, wait for the image to be published, press *Update
now*. The updater pulls the image; if it is newer, rentalkit is stopped and started
from it, so the page is away for about a minute. Load it again: it says "Updated on
...: from `abc1234` to `def5678`". If there was nothing newer it says so. Nothing is
updated unless the button is pressed.

What to know about it:

- The updater has the Docker socket, which is full control over Docker on the host.
  rentalkit does not get it: it only sends "update now" with the token to the updater,
  inside the network of the two containers. The updater publishes no port, and it
  looks at no other container than rentalkit (the label on the service).
- To have the updater look by itself as well, once a day, take the `#` away from
  `WATCHTOWER_HTTP_API_PERIODIC_POLLS` in the compose file and run `up -d` again. Then
  every push to `main` reaches the host without anybody looking at it first.
- The updater is not updated by the button. Now and then:
  `docker compose -f docker-compose.image.yml pull updater` and `up -d`.
- If the button says that the update did not work, the reason is in the line under it
  (the token was refused, the updater could not be reached) and in
  `docker logs rentalkit-updater`. Updating by hand always works:
  `docker compose -f docker-compose.image.yml pull` and `up -d`.
- With the image built on the host there is nothing to pull, so there is no button:
  the Overview shows the version and says that updating from there is not set up.

### macOS (launchd) or cron

`scheduling/com.rentalkit.sync.plist` and `scheduling/crontab.example` run
`rentalkit sync --all` every 20 minutes. A laptop does not run the job while it sleeps.

### Rate limits

A full sync lists the reservations twice, once for the reservations themselves (12
months back, 24 months ahead) and once for the conversations, each time in pages (100
reservations a page with Hospitable, Hostex and Smoobu). Then it makes one message call per
booking whose stay touches the days from 30 days ago to two years ahead, one for each
conversation outside those days that holds a reply of yours which the platform has not
shown yet, and one more message call for each conversation that has a picture waiting
from an earlier run (25 at most in one run).

Beds24 allows 100 credits per 5 minutes and does not publish the cost per call, Smoobu
allows 700 requests per minute. Hostex allows 1,200 requests a minute for an account, 600
a minute for one kind of request, 120 a minute for readings and writes of a listing's
calendar, and for one conversation five messages in five seconds and ten in a minute.
Hospitable allows two readings of one conversation and
two messages to one reservation per minute, and fifty messages in five minutes over all
reservations: a conversation read less than half a minute ago is not asked for again,
a third reading of one conversation within a minute is not sent (the error says how many
seconds are left), and a third message to one reservation within a minute waits. The
client reads the rate-limit headers and waits on HTTP 429; only a refusal right after a
reading of the same conversation is not waited for, and is reported for that
conversation alone, with the reason `HTTP 429, read again too soon`. The count is kept
by each process for itself: a command typed while the web application runs can still
be refused by the platform. Check the real cost with spike S5 before relying on the
20-minute schedule. `--ahead` is used as given, so a smaller one
(`--sync-ahead` with `web serve`) means fewer conversations to read.

## Capability matrix

From the published API descriptions; update it after the spikes. `rentalkit backend
info` prints the live version with notes.

| Capability | Beds24 | Hospitable | Hostex | Smoobu |
| ------------ | -------- | ------------ | -------- | -------- |
| Read reservations | Yes | Yes | Yes | Yes |
| Read calendar prices | Yes | Yes | Yes (of one listing: the property's listing on the channel named in the config) | Yes |
| Write prices | Yes | Yes (in the currency's smallest unit; applied in the background and checked for up to a minute; up to 1,095 days ahead) | Yes (whole amounts; to that one listing; applied in the background and checked for up to a minute; up to 1,095 days ahead) | Yes |
| Write min stay | Yes | Yes (with the price) | Yes (as the minimum stay for an arrival on that day, in a second request) | Yes |
| Base price and default min stay | No | Yes in the API description (the nightly and the weekend rate, published as beta; the default minimum stay by weekday, and which channels have one of their own); **not live-verified** | No | No |
| Closed nights, with the reason | Yes (closed or not; reserved where a stay holds the night) | Yes (reserved or blocked) | Yes (of the property; closed or not; reserved where a stay holds the night) | Yes (closed or not; reserved where a stay holds the night) |
| Block and open nights | No | Yes in the API description (only the availability is sent); **not live-verified** | Yes in the API reference (on the calendar of the property, passed on to every channel in the background); **not live-verified** | No |
| Read messages | Yes | Yes (a conversation at most twice a minute; a third reading within the minute is not sent) | Yes (a conversation belongs to a guest, not to a stay) | Yes |
| Send text message | Yes (OTA bookings only) | Yes (two a minute per reservation; delivered in the background) | Yes (nothing says whether the channel delivered it) | Yes |
| Mark message read | Yes | No (kept locally) | No (kept locally) | No (kept locally) |
| Guest attachments | Yes in the API spec, as content inside the message (a link is accepted too); **not live-verified** | Yes in the API description, as links on the message; it does not say how long a link works, so a download always follows a fresh reading of the conversation (pictures are downloaded, videos only listed); **not live-verified** | Yes in the API reference for the identity pictures of a reservation, as links; the shape of a file sent in a message is not published, a link found in it is used; **not live-verified** | Not documented; treated as unsupported |
| Invoice / financial data | Yes (invoice items on the booking; payments shown apart) | Yes (host side of the financials, discounts and adjustments included) | Yes (the rate details of the reservation, the commission as a deduction; no payout is named) | Partial (price elements) |
| Guest country | Yes | No | Yes (of the guest who booked) | No |

A feature the active backend cannot do fails with a clear
"`<feature>`: not supported by `<backend>`" message. Where attachments do not arrive,
documents still get in with `rentalkit docs add` or the upload on the *Guests* page.

## Before trusting it: the spikes

The adapters follow the published API descriptions. These checks against a real account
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
photo is written unencrypted).

The write test adds 1 to the price of one date and then writes the old price back. On a
platform that applies a write in the background (Hospitable) it reads the date again for
up to a minute after the write, as `prices push --apply` does, and says how long the
write took to show; it does the same after the restore, unless the test price never
showed (the date then shows the old price whether or not it was written back). A write
that does not show in that time is reported as not visible yet, with the command to look
again a few minutes later; only on a platform that writes at once does a price that
differs after the restore mean that you have to set it by hand.

Known open points:

- **Beds24**: which field holds the Airbnb confirmation code (`apiReference` is assumed); whether attachment content really arrives and for how long; whether the calendar `to` date is inclusive; the format `modifiedFrom` expects; whether a booking asked for by its id is returned when its stay is over; the expected Airbnb payout needs Channel Manager > Airbnb > Invoice enabled.
- **Hospitable**: whether the invoice lines of a reservation with a discount add up to the revenue; whether an amount in a currency without decimals arrives in whole units; how long after a calendar write the new prices show (the write test says); whether a message sent from here comes back with its reference; whether a message is first listed without the booking site's id and later with it; how long an attachment link works and whether it needs the token; whether a booking cancelled on the booking site shows as cancelled after the next sync (`reservations list --all`); whether a reservation in the state `unknown`, which the list cannot be asked for by name, is still listed; whether a token without write access is refused with HTTP 403; whether a guest who comes back shares one conversation over two reservations.
- **Hostex**: whether the reservation list is complete without a total (a page that is not full is taken for the last); whether the commission in the rate details comes with a minus sign (it is counted as a deduction either way) and whether the details add up to what is paid out; what a file sent in a message looks like in `attachment` (its shape is not published); whether an answer of an automation other than HostGPT can be told from one the host wrote; how long after a price write the listing's calendar shows it, and what the calendar shows when the channel refuses it; whether `inventory` is 0 for a night that is booked or blocked; how long a picture link works; whether a message is in the conversation right after it was sent.
- **Smoobu**: whether the `from`/`to` filters select stays that touch the window or arrivals in it; which field holds the time of a message; whether a sent message is taken as plain text; whether an attachment field exists; the `/api/rates` shapes.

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

- Documents and guest records are encrypted at rest (Fernet); the key is in the OS keychain (or the encrypted secrets file in a container). Folders are `0700`, files `0600`. Lose the key and they are gone. If the key is missing while encrypted documents exist, nothing new is stored until it is back, so that the loss is noticed and not papered over with a new key.
- `docs_dir` should sit outside any cloud-synced folder; rentalkit warns if it looks like one.
- Guest documents are read on your own machine. No image, no recognised text and no guest record is sent to any service, including the reply assistant, whatever the settings.
- The reply assistant is off by default. With `provider = "local"` conversation text goes to your own model server; with `provider = "anthropic"` it goes to Anthropic. `rentalkit assistant status` says which before you use it. It never sends a message.
- A picture of a cleaner's statement is not kept: no file of it stays, and nothing of it goes into the database or a log. `rentalkit cleaning read` holds it in memory only, and so does the web page: what is sent through the forms of the *Cleaning* page is never put into a temporary file. The stored lines hold days, amounts and notes, and no guest data.
- Who reads that picture is `reader` under `[cleaning]`. With `reader = "ocr"`, the default, it is read on your own machine and nothing leaves it. With `reader = "assistant"` one request goes to the model of `[assistant]`: to your own model server with `provider = "local"`, to Anthropic with `provider = "anthropic"`; with `provider = "off"` the picture is refused and nothing is sent. The request is not repeated after a failure, and to Anthropic it is made only with the key stored by `rentalkit assistant setup`. That request holds the picture (of a PDF the first page), turned upright, scaled down to at most 2000 pixels on its longer side and written again as a JPEG without the place, time and device a photo carries, and the instructions for reading it, with how dates are written and the month you named or today's date. It holds no stay, no guest, no agreed fee and no file name. What is written on the sheet goes as it is. The command and the page say where the picture goes before it is sent, and the log gets the provider and the size of what was sent. It is the only picture that can go to a model.
- The stays calendar (`rentalkit web feed`) is the only page read without the login, and only with the key of its address; it is off until a key is made. It says when the house is let and to how many, never who stays or what they paid; a wrong key and a calendar that is off get the same answer.
- The web pages read nothing of a form before the login is known. A request that changes something is answered from its headers alone when nobody is logged in (the way to the login) or when it is larger than its page takes (a sentence): nothing of it is read into memory or into a file.
- Export files are written only when you ask, readable by you only, and uploaded by you. A per-guest file holds personal data: delete it after the upload.
- The ledger holds the booking's guest name next to the money of the stay, and of the documents and the guest register only how many there are. Its file is written only when you ask and is readable by you only; `rentalkit ledger --no-names` writes it without the names.
- Retention is yours to decide: `retention_days`, `docs purge`, `guests purge`. Days count from the end of the stay; for a document from the day it was stored, when that is later. Purging a guest erases the personal data and keeps the nationality, so past head counts stay right. No legal assumption is built in.
- Logs and the audit table hold ids, counts and sizes only: no message text, guest names, document contents, prompts, drafts, tokens or secrets. Auth headers are redacted in debug output. With `-v` only rentalkit's own debug lines are printed: each request to the platform's API with its path and status, never a whole link or a token.
- Message text and guest names from the channel manager are stored unencrypted in the SQLite cache (file mode `0600`).
- `.gitignore` covers the database, spike output, CSV exports and, at the top of the checkout, the `.json` and `.txt` files that `export run` writes. Test fixtures are synthetic; never commit a real API response.

## Layout

```
src/rentalkit/
  cli.py            typer app, thin
  config.py         settings, paths, guard rails, backend selection
  secrets.py        OS keychain, or encrypted file for containers
  models.py         Reservation, Message, Attachment, Guest, InvoiceLine, PriceRange, PricePeriod,
                    PriceVersion, CalendarDay, CleaningLine, CleaningStatement
  countries.py      ISO country codes
  store.py          SQLite cache + audit log + saved price periods + price history
  backends/         base.py (protocol, capabilities), factory.py, http.py, beds24.py, hospitable.py,
                    hostex.py, smoobu.py
  services/         reservations, reports, prices, messages, documents, invoices, sync,
                    periods (price periods for another year), saved_periods (against the
                    calendar), price_history (what every night cost before),
                    availability (closed nights, blocking and opening),
                    update (the button that asks the updater for the newest image),
                    diagnose (attachment check), idscan (document reader),
                    guests (register), exports (profiles), ledger (one row per stay),
                    knowledge (past answers), assistant + assistant_local + assistant_claude,
                    cleaning (the cleaner's statement and its check)
  templates/        message templates
  web/              FastAPI app, pages, stylesheet
docs/examples/      example export profiles with invented codes, an example cleaning statement
tests/
  contract/         one suite run against every adapter, HTTP mocked
  unit/             services, store, CLI, web
  live/             read-only smoke tests (--live)
  fixtures/         synthetic JSON only
spikes/             verification scripts
deploy/nas/         docker compose for an always-on host
scheduling/         launchd plist, cron line
```

Only `backends/` knows a platform's JSON. Money is `Decimal` everywhere; adapters convert
to whatever the platform uses.
