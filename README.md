# carodi

A personal opportunity funnel. Pluggable sources in, one eligibility filter,
one Telegram digest a day.

```
sources ──► geo ──► sponsors ──► rules ──► dedupe ──► store ──► Telegram
```

The aggregation is not the point. Anyone can pull ten thousand postings; almost
all of them are ones you cannot legally take. The point is the filter — in
particular the join against government registers of employers licensed to
sponsor a foreign worker, which is what turns "10,000 jobs" into "the ones that
could actually hire you".

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

.venv/bin/carodi sources                     # what is wired up
.venv/bin/carodi run --dry-run --explain     # run the funnel, print to console
```

`--dry-run` records no matches and notifies nobody (it does cache LLM
extractions, which cost quota), so you can tune the profile
freely. `--explain` prints why things were rejected, which is the actual
tuning loop:

```
    309  no required keyword
    241  excluded title (senior)
     28  onsite in unknown location, not a target country
      4  GB employer not on sponsor register
```

If a category is throwing away things you wanted, that is a `config/profile.yaml`
edit, not a code change.

## The two files you actually maintain

**`config/profile.yaml`** — who you are and what counts as a match. Target
countries, excluded titles, required keywords, scoring weights. This *is* the
filter.

**`config/deadlines.yaml`** — the curated scholarship/fellowship calendar.
Scholarships are not a feed: there are a few dozen, on fixed annual dates.
Scraping them daily gets you 364 days of "nothing new" and one day where you
are already too late. So they live in a hand-maintained file that re-announces
each entry at T-120/90/60/30/14/7/3/1 days.

> The dates shipped in `deadlines.yaml` are *typical* dates, seeded so the
> calendar works on day one. They are marked `verify-date` and several shift by
> weeks year to year. Confirming them against each programme's site is the
> single highest-value hour of work in this project.

## Sponsor registers

The highest-value filter, and the one piece that needs manual setup — see
[`data/registers/README.md`](data/registers/README.md).

```bash
carodi registers                                  # health check, exits non-zero if missing
carodi registers --probe "Monzo" "Some Startup"   # test the fuzzy matcher
```

**Until you download them, every onsite role in GB/NL is rejected** for lack of
a sponsor match — which looks exactly like a working filter that found nothing.
That is why `registers` is its own command.

## Adding a source

One file, one config entry, no pipeline changes:

```python
@register("my_board")
class MyBoard(Source):
    def __init__(self, name: str, url: str):
        self.name, self.url = name, url

    def fetch(self) -> Iterator[Opportunity]:
        for row in self._get_json(self.url):
            yield Opportunity(source=self.name, title=..., org=..., url=...)
```

Import it in `carodi/sources/__init__.py`, add it to `sources.yaml`, then:

```bash
carodi check my_board     # fetch it raw, bypassing the pipeline
```

Sources are isolated — one board returning HTML instead of JSON logs a warning
and the run continues. Failed sources are named in the digest footer.

Many boards need no Python at all: `rss` and `json_board` are config-driven.

### Built-in sources

| Kind | Types |
|---|---|
| Company hiring systems | `greenhouse` `lever` `ashby` `workday` `smartrecruiters` `workable` `recruitee` `personio` `teamtailor` `amazon` |
| Job boards and lists | `rss` `json_board` `himalayas` `simplify` `hn_whoishiring` |
| Public employment services | `eures` `jobtech` `arbeitsagentur` `gov_json` |
| Middle East and Türkiye | `for9a` (scholarships; off, it blocks servers) `techcareer` `youthall` |
| Not jobs | `deadlines` (your calendar) `opportunity_blogs` (scholarships, fellowships, exchanges, competitions) `devpost` (hackathons) |

Some hiring systems list jobs without their text. Those sources also have a
`read(opp)` method, called only for roles whose title, country and sponsor
already qualify. The text is kept, so each posting is downloaded once.

Things that are not jobs are marked `open_call` and judged by `open_calls` in
`profile.yaml`: country does not matter, funding, field and closing date do. At
most `extras_limit` a day are sent, on top of the job picks.

## Telegram

```bash
export CARODI_TELEGRAM_TOKEN=...     # from @BotFather
export CARODI_TELEGRAM_CHAT_ID=...   # message the bot, then check getUpdates
carodi run
```

Each morning you get one short summary, then a card for each pick, with its own
buttons. Only the summary makes a sound, and an empty day is silent.

- **✅ Applied / ⭐ Save / 👎 No** act on that job, and the card shrinks to one
  line. Every tap can be undone.
- **👎 No** then offers a reason. It's optional. *Never this employer* is the one
  that changes what you see.

| command | |
|---|---|
| `/picks` | five more open matches you haven't decided on |
| `/saved` | jobs you saved |
| `/held` | what was held back, and why |
| `/stats` | what you were sent and what you did about it |
| `/settings` | picks per day, languages, countries, job types, ruled-out employers |
| `/exclude consultant` | hide job titles containing a word |
| `/include game developer` | look for more titles |

Settings changed here are stored in the database, on top of the config files,
and apply from the next digest. *Reset to defaults* removes them. Everything
else is edited in `config/` and pushed (see [Deploying](#deploying)).

Buttons and commands need the bot running (`carodi bot`, or
`carodi-bot.service` when deployed). The digest arrives without it.

## Five picks, not twenty matches

The first version sent the top twenty every day. In four and a half months it
delivered 2,668 jobs and got no applications: most were roles its own LLM stage
had already read and called unsuitable. So matching now has three outcomes:

| | |
|---|---|
| **rejected** | you can't take it: wrong field, wrong country, no sponsor licence |
| **held** | you could apply, but it would waste an evening |
| **pick** | worth applying to; the best `digest_limit` go out each day |

A role is held when it needs a language you don't speak (`identity.languages`),
asks for too much experience, rules out sponsorship, or hasn't been read yet.
Held roles are kept with their reason, because the reading is sometimes wrong.

Picks are not padded: a day with two gets two. Each kind (job, internship, PhD)
gets a place when it has a match, and one employer gets at most two. A posting
no source has returned for two days counts as closed and is not sent.

Deadline alerts come on top of the limit, and always go out.

From the terminal:

```bash
carodi open                              # open picks you haven't decided on
carodi mark af31beef7ef1798a applied
carodi mark 267130524de43755 skipped --note "no sponsorship"
```

## Running with Docker

```bash
docker compose build
CARODI_UID=$(id -u) CARODI_GID=$(id -g) docker compose run --rm carodi run --dry-run
```

The image pins Python 3.13 rather than tracking whatever the host ships — on a
very new Python, `pydantic-core` and `rapidfuzz` may have no prebuilt wheel and
pip falls back to compiling Rust and C++ from source. Pinning the runtime is
most of the reason to containerise this.

`config/` mounts read-only and `data/` read-write, so you can edit
`profile.yaml` or refresh a register without rebuilding, and the SQLite
database survives `docker compose build`. `CARODI_UID`/`CARODI_GID` make the
container write as you instead of as root — set them or the compose default of
`1000:1000` applies.

## Deploying

Three sets of units ship, all doing the same thing by different means:

| | runs as | how |
|---|---|---|
| `deploy/docker/` | you, user service | `docker compose run` — **recommended** |
| `deploy/venv/` | you, user service | a virtualenv in the checkout |
| `deploy/system/` | root, system service | a virtualenv in `/opt/carodi` |

### Docker as a user service (recommended)

Needs no sudo at all, provided you are in the `docker` group.

```bash
cd ~/repos/carodi
docker compose build

printf 'CARODI_TELEGRAM_TOKEN=...\nCARODI_TELEGRAM_CHAT_ID=...\n' > .env
chmod 600 .env

mkdir -p ~/.config/systemd/user
cp deploy/docker/carodi.service deploy/docker/carodi.timer \
   deploy/docker/carodi-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload

systemctl --user enable --now carodi.timer        # the daily digest
systemctl --user enable --now carodi-bot.service  # the Triage buttons

loginctl enable-linger "$USER"     # fire even when you're not logged in
```

Two units, different shapes: `carodi.timer` fires a oneshot run each morning,
while `carodi-bot.service` stays up to receive button taps and restarts on
failure. The digest works without the bot — you just get no buttons.

Updates need no login. Before each run, `deploy/docker/update.sh` pulls `main`,
builds it and checks that the config loads (`carodi validate`). If any of that
fails, it goes back to the version that worked and sends you a message, and the
digest runs as usual. So **whatever you push to `main` is live by the next
morning**: protect the GitHub account with two-factor login.

Two things still need the server: secrets in `.env`, and changes to the systemd
unit files, which have to be copied again.

```bash
systemctl --user list-timers carodi.timer
journalctl --user -u carodi.service -n 50
systemctl --user start carodi.service      # run one now, off-schedule
```

> `deploy/system/` sets `ProtectHome=true`, so those units cannot read a repo
> under `/home`. Use them only with the tree copied to `/opt/carodi`.

`Persistent=true` means a reboot or downtime runs the missed digest rather than
silently skipping a day — which would also skip that day's deadline alerts.

The timer is pinned to `Europe/Nicosia` rather than the host clock, so the
digest stays at 08:00 local through daylight-saving changes. Edit `OnCalendar`
for your own timezone.

## Testing

```bash
.venv/bin/pytest -q
```

The suite is entirely offline — no network in tests. Use `carodi check <source>`
to exercise a live source by hand.

## What is deliberately not here

- **No LLM decisions.** The model reads postings and reports facts; the rules
  decide what they mean. It can get a role held back, where you can still see
  it, but it can never reject one or rescue one that was rejected.
- **No web UI, no accounts, no multi-tenancy.** One user: you.
- **No scraping of LinkedIn/Indeed.** They fight scrapers, and you would spend
  all your time on proxies instead of on the filter.
