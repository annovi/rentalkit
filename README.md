# rentalkit

A Python toolkit for short-term rental hosts. Airbnb gives individual hosts no API, so
rentalkit talks to a channel manager that is an approved Airbnb software partner and
puts the same commands on top of whichever one you use:

| Backend | Status |
|---------|--------|
| Beds24 (API V2) | Follows the published API description. Tested against mocks only. |
| Hospitable (Public API v2) | Follows the published API description (as of December 2026). Tested against mocks only. |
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
- **Messages**: sync threads, inbox, reply with free text or a template.
- **Guest documents**: every attachment guests send (typically ID photos) is saved encrypted on local disk.
- **Guest register**: passports, ID cards and driving licences are read on your own machine and proposed as guests for you to check.
- **Export files**: files for a statistics office or a guest registration portal, described by small profile files. You install a profile somebody already wrote, or write one once.
- **Knowledge base**: the questions guests asked before and what you answered, searchable.
- **Reply assistant**: suggests a reply from a model on your own machine or from Claude. It only ever drafts: you read, edit and send.
- **Invoices**: per-booking financial lines exported as CSV or JSON.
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
| When prices change | Edit the CSV, dry run, apply | `rentalkit prices push` |
| Now and then | `rentalkit auth status`; back up the data folder and the key; purge old documents | |

## Updating from an earlier version

```sh
git pull
uv sync
```

There is no migration step. The database is upgraded in place the first time a command
or the web interface opens it, and the stored documents stay as they are. With the
container: `git pull`, then `docker compose up -d --build` in `deploy/nas`.

An earlier version stored the conversations of older stays as text only and kept no
record of the pictures in them, so no command knew afterwards that those pictures
exist. Fetch them once after updating:

1. `uv run rentalkit docs sync --past` reads those stored conversations again, which
   tells it what they hold, and downloads their pictures. It prints
   "Read N earlier conversation(s) again to find their attachments." and how many
   documents it stored. A picture the earlier version had given up on in one of these
   conversations is tried again with them. One run reads up to 300 conversations: as
   long as it also says how many more are still to be read, run it again. A conversation
   that cannot be read at that moment is named by its code and tried again by the next
   run. One that the platform itself refuses a second time (it answers, say, HTTP 404
   for it) is put aside: the command names it with that answer and no longer counts it
   among the ones still to be read, so the reading comes to an end. `docs check` and the
   *Documents* page go on naming it, and `docs sync --reservation` asks for it again.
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
  it looks two years ahead where it looked one. The first run stores their messages and
  downloads their pictures, so it takes longer than the runs after it. The reservation
  list is read 24 months ahead where it was read 12.
- **`--ahead` is used as given.** A scheduled command whose `--ahead` is smaller than
  its `--days` reads fewer conversations than it did.
- **New documents are read for guest data a few at a time**: about two minutes of a
  run, the newest stays first. After a large download a note says how many are left for
  the next runs; `rentalkit guests scan` reads them all at once.
- **An older conversation can show as unread again.** A scheduled message or automatic
  reply is now told apart from an answer of yours, so a conversation that ends with
  one counts as waiting for you once it has been read again. Mark it read.
- **The lines a run prints have new texts**, with the reason for each thing that could
  not be done (see [Running it on an always-on machine](#running-it-on-an-always-on-machine)).
  A script that reads the log has to follow. `-v` prints rentalkit's own lines only.
- **A note that a reply may not have reached the guest**, set before the update, is
  dropped a week after the reply was sent; one set from now on stays a week from the
  day it was set.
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
uv run rentalkit auth status                   # is the credential accepted? (see below)
uv run rentalkit backend info                  # capability table of the active backend
```

`auth setup` prints the unit ids to copy into the config file. Credentials go to the OS
keychain (through `keyring`) and nowhere else. Never paste them into files or chats.

`auth status` asks the platform whether it accepts the credential. Beds24 also reports
the scopes of the token, when it expires and the credits left; Smoobu the requests left.
For Hospitable the check shows nothing more than that the token is accepted: it reads the
list of properties, so it cannot tell whether the token may write. A write the token may
not make is refused when it is tried, and the message then says that the token is
accepted but may not do this. A credential that is not accepted, and a token that may
not do what was asked, are both replaced by a new one, stored with `rentalkit auth setup`.

| Backend | What to create first |
|---------|----------------------|
| Beds24 | A daily price on the room connected to Airbnb, then an **invite code** (Settings > Marketplace > API, valid 24 hours) with scopes `all:bookings`, `all:bookings-personal`, `all:bookings-financial`, `all:inventory`, `read:properties`. Refresh tokens expire after 30 days unused, so run a sync at least monthly. |
| Hospitable | A paid plan and a **Personal Access Token** with read and write (Apps > API access > Access tokens). A token that is limited to certain network addresses works only from a machine that has one of them. |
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
- Prices are shown with the decimals they have, at least two and at most four: `120.00`, and `45.505` in a currency with three decimals.
- After writing, the calendar is read again, every date is checked, and an audit record (time, backend, CSV hash, before, after) is stored in SQLite. The record is stored for every write that was sent, also when the reading after it fails or you interrupt the command: the error then says what is known, that the platform took the prices and only the check is missing, or that the write itself was interrupted. Look with `prices show` before you write a second time.
- Hospitable takes a write and applies it in the background. The command says so before it waits, and the calendar is read again for up to a minute: let it finish. If the new values still do not show then, the answer is "took the prices and applies them in the background": nothing was refused and nothing is verified yet. Look again with `prices show` a few minutes later before you write a second time.
- Hospitable takes prices up to 1,095 days ahead, and a price must be a whole number of the currency's smallest unit (cents for EUR, whole units for JPY). A file that goes further, or holds a price such as `133.333` for a calendar in EUR, is refused in the dry run and in the preview on the *Prices* page: the message gives the last date that can be written, or the price and its dates.
- When the platform refuses a write, the message gives its reason. On Hospitable it adds that nothing was changed; on a platform that writes at once it lists the dates that do not hold the new price, or says that every date shows the new values. A long file is sent to Hospitable in parts of 60 dates: if a later part fails, or an answer is lost on the way, the message says so and that the dates sent before may still change, so read the calendar again before you write a second time.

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
rentalkit docs add HMXXXXXXXX passport.jpg id-back.pdf   # a file that came another way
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
refuses twice is put aside instead of being offered again and again: `docs sync --past`,
`docs check` and the *Documents* page name it with the platform's answer, and the button
on its conversation page, or `docs sync --reservation`, asks for it once more. A file
over 50 MB that was left out is listed on the *Documents* page too.

**How a download works.** A channel manager hands out a picture as a link. How long a
link works is not the same everywhere and not always written down: Beds24's
documentation says about an hour; Hospitable's published API description says nothing
about it. That is why a link stored earlier is never relied on. A picture is always asked for right after its
conversation was read, with the link that reading gave: the scheduled sync does both in
one go, and anything that is still waiting later has its conversation read again first.

Every attachment has a state, shown under its message on the conversation page, on the
*Documents* page, by `messages show` and by `docs check`:

| State | Meaning | What to do |
|-------|---------|------------|
| `stored` | Saved, encrypted. | Nothing. |
| `duplicate` | The same file is already stored. | Nothing. |
| `pending` | Waiting for the next sync; a failed try is repeated a few times. | Nothing. |
| `skipped` | Known, but the stay is outside the days the sync covers. | `docs sync --reservation`, the button on the conversation page, or `docs sync --past`. |
| `missed` | The download failed; the reason is kept and shown. As long as the sync reads its conversation, the picture is tried again at the next runs, five tries in all. | `docs sync --retry-missed`, *Try all of them again* on the *Documents* page, or the button on the conversation page. |
| `dismissed` | Missed, and you said it is dealt with. | Nothing; asking for that conversation's pictures tries it again. |
| `ignored` | A video, or a file over 50 MB. Only pictures and PDF files up to that size are kept; the reason is shown. | Look at it on the booking platform. |
| `purged` | Deleted with the documents of the stay. | Nothing. |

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
a token, so it is safe to pass on when you ask for help. A picture that waits with the
reason "the platform allows two readings of a conversation a minute" has nothing wrong
with it: two commands ran close together, and the next run fetches it. If the platform
no longer hands the file out, or only in a form that needs its own login, no tool can
download it: save it from the booking site yourself and store it with `docs add` (web:
*Guests* > a reservation > Upload), then put the entry aside with `docs dismiss` or
*Dealt with* on the *Documents* page. That
is also the way in when the backend does not deliver attachments at all or a guest
sends the document by mail. A guest can also take a message back on the booking site;
its picture is then gone from the conversation.

With Beds24, its documentation says a picture from Airbnb stays available for an hour
and that *Reload messages* in the Beds24 control panel fetches it again: press that
for the booking, then download the conversation's pictures here within the hour.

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
shown as assumed. Only Beds24 gives a booking's country: with Hospitable and Smoobu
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
| Overview | Stays in house, next arrivals with their register status, unread threads, missed and waiting attachments, last sync and why it failed when it did, *Sync now*. |
| Reservations | The list, filtered. |
| Messages | Inbox and threads; what became of each attachment and a button to download the ones not stored; similar past questions; *Suggest a reply*; preview, then send; a reply that is still being delivered, or that the conversation never showed. |
| Guests | Per month: booked, registered, to review. Per reservation: check, edit, add, upload a document, read again. |
| Exports | Install a profile bundle, fill in the values that are yours; each profile has its own form with the month or the day filled in; check what would be left out, download. |
| Knowledge | Search past questions; the most frequent ones. |
| Report | The monthly report. |
| Prices | Upload a CSV, see the diff, type the confirmation. |
| Documents | The stored documents; view one; the attachments that could not be downloaded, with the reason, *Try all of them again* and *Dealt with*; *Fetch the pictures of earlier stays*. |
| Invoices | Export. |
| Backend | Capabilities and credential status. |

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

- A conversation that could not be read is listed by its reservation id with the
  reason: the HTTP status the platform answered with, or the kind of error when there
  was no usable answer. Nothing has to be done: the next run reads it again, and the
  line says so. Of a long list the first ten are named and the rest counted.
- When three conversations in a row get no answer, or still an error on the platform's
  side after several tries (HTTP 500 and up; with Smoobu only 502 to 504, because
  Smoobu answers a wrong request with a plain 500), one more is asked for, from the
  other end of the list. When that one gets no answer either, the run stops asking, so
  that it does not wait for every conversation in turn: the others are counted as not
  tried, and the run goes on with the pictures of the conversations it did read. When
  it answers, the platform is there and the reading goes on, so a few bookings next to
  each other whose conversations fail for good do not keep the others from being read.
  An answer that refuses one conversation by itself does not count at all. When the
  list of reservations that the conversations are chosen from gets no answer, no
  conversation is asked for in that run. When a run stops asking, a picture that waits
  for its conversation to be read again waits for the next run, and that does not count
  as a failed try.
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
`rentalkit sync --all` ends with exit status 1 when a run had an error.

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

### macOS (launchd) or cron

`scheduling/com.rentalkit.sync.plist` and `scheduling/crontab.example` run
`rentalkit sync --all` every 20 minutes. A laptop does not run the job while it sleeps.

### Rate limits

A full sync lists the reservations twice, once for the reservations themselves (12
months back, 24 months ahead) and once for the conversations, each time in pages (100
reservations a page with Hospitable and Smoobu). Then it makes one message call per
booking whose stay touches the days from 30 days ago to two years ahead, one for each
conversation outside those days that holds a reply of yours which the platform has not
shown yet, and one more message call for each conversation that has a picture waiting
from an earlier run (25 at most in one run).

Beds24 allows 100 credits per 5 minutes and does not publish the cost per call, Smoobu
allows 700 requests per minute. Hospitable allows two readings of one conversation and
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

| Capability | Beds24 | Hospitable | Smoobu |
|------------|--------|------------|--------|
| Read reservations | Yes | Yes | Yes |
| Read calendar prices | Yes | Yes | Yes |
| Write prices | Yes | Yes (in the currency's smallest unit; applied in the background and checked for up to a minute; up to 1,095 days ahead) | Yes |
| Write min stay | Yes | Yes (with the price) | Yes |
| Read messages | Yes | Yes (a conversation at most twice a minute; a third reading within the minute is not sent) | Yes |
| Send text message | Yes (OTA bookings only) | Yes (two a minute per reservation; delivered in the background) | Yes |
| Mark message read | Yes | No (kept locally) | No (kept locally) |
| Guest attachments | Yes in the API spec, as content inside the message (a link is accepted too); **not live-verified** | Yes in the API description, as links on the message; it does not say how long a link works, so a download always follows a fresh reading of the conversation (pictures are downloaded, videos only listed); **not live-verified** | Not documented; treated as unsupported |
| Invoice / financial data | Yes (invoice items on the booking; payments shown apart) | Yes (host side of the financials, discounts and adjustments included) | Partial (price elements) |
| Guest country | Yes | No | No |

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
- Documents are read on your own machine. No image, no recognised text and no guest record is sent to any service, including the reply assistant.
- The reply assistant is off by default. With `provider = "local"` conversation text goes to your own model server; with `provider = "anthropic"` it goes to Anthropic. `rentalkit assistant status` says which before you use it. It never sends a message.
- Export files are written only when you ask, readable by you only, and uploaded by you. A per-guest file holds personal data: delete it after the upload.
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
  models.py         Reservation, Message, Attachment, Guest, InvoiceLine, PriceRange, CalendarDay
  countries.py      ISO country codes
  store.py          SQLite cache + audit log
  backends/         base.py (protocol, capabilities), factory.py, http.py, beds24.py, hospitable.py, smoobu.py
  services/         reservations, reports, prices, messages, documents, invoices, sync,
                    diagnose (attachment check), idscan (document reader),
                    guests (register), exports (profiles),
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
