# muckrake

A reusable pipeline for crawling public data sources into
[FollowTheMoney](https://followthemoney.tech/) (FtM) entities, resolving duplicates
across sources, and publishing immutable releases to a read-only database.
It is partly inspired by [`zavod`](https://zavod.opensanctions.org/) and
[other tools in the FollowTheMoney ecosystem](https://followthemoney.tech/community/stack/).

> [!WARNING]
> This is a work in progress. Expect breaking changes and incomplete features.

muckrake ships no datasets of its own: a project keeps its crawlers in its own
repository, pins a muckrake release and runs muckrake from there. Working on
muckrake and a project together is in
[CONTRIBUTING](CONTRIBUTING.md#developing-muckrake-with-a-project). [OpenLobbying](https://github.com/openlobbying/openlobbying)
(UK lobbying and political finance) is the main project built on it.

- [Quickstart](#quickstart)
- [Installation](#installation)
- [How it works](#how-it-works)
- [Guides](#guides): [writing a crawler](#writing-a-crawler), [entity extraction](#entity-extraction-ner), [deduplication](#deduplication), [releases](#releases-and-publishing), [deleting old artifacts](#deleting-old-artifacts), [Postgres](#using-postgres), [measuring the pipeline](#measuring-the-pipeline)
- Reference: [CLI](docs/cli.md), [strict crawling](docs/strict-crawling.md), [environment variables](docs/env.md), [NER](src/muckrake/extract/ner/README.md), [dedupe review](src/muckrake/dedupe/README.md), [changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md)

## Quickstart

Crawl the bundled example dataset, publish it, and search it, using SQLite only
(no Docker, no network access after installation). You need
[uv](https://docs.astral.sh/uv/) and the ICU and LevelDB libraries (see
[Installation](#installation); on macOS, `brew install icu4c pkg-config leveldb`).

```bash
git clone https://github.com/openlobbying/muckrake.git
cd muckrake

# macOS only: let the PyICU build find Homebrew's ICU
export PKG_CONFIG_PATH="$(brew --prefix icu4c)/lib/pkgconfig"
uv sync

# Discover the example dataset in examples/hello_dataset/
export MUCKRAKE_DATASET_PATHS=examples
# release-publish writes to a separate published database, and refuses to run without one
export MUCKRAKE_PUBLISHED_DATABASE_URL=sqlite:///data/published.db

uv run muckrake list
uv run muckrake -v crawl hello       # writes data/datasets/hello/statements.pack.csv
uv run muckrake -v load hello        # loads it into the working DB, data/muckrake.db
uv run muckrake release-build hello  # prints "Built release 1"
uv run muckrake -v release-publish 1 # copies release 1 into data/published.db
uv run muckrake search acme --pretty # finds the two example companies
```

`-v` turns on progress logging; without it, `crawl`, `load` and `release-publish`
print nothing on success. The example crawler is
[`examples/hello_dataset/crawler.py`](examples/hello_dataset/crawler.py): copy it
as the starting point for your own.

## Installation

muckrake needs Python 3.13 (uv installs it) and two system libraries that some
dependencies compile against:

- **ICU** and **pkg-config**, for PyICU (used for name normalisation). Required.
  - macOS: `brew install icu4c pkg-config`. Homebrew doesn't link `icu4c` into
    the default search path, so export
    `PKG_CONFIG_PATH="$(brew --prefix icu4c)/lib/pkgconfig"` before `uv sync`.
  - Debian/Ubuntu: `sudo apt-get install libicu-dev pkg-config`.
- **LevelDB**, for plyvel, only for the `xref`, `dedupe`, `dedupe-edges` and
  `export` commands. plyvel is in the `leveldb` extra (`uv add 'muckrake[leveldb]'`)
  and in this repo's dev dependencies; it has no binary wheels, so installing it
  compiles it against the LevelDB headers. Without it, those four commands say
  which extra to install, and every other command works.
  - macOS: `brew install leveldb`.
  - Debian/Ubuntu: `sudo apt-get install libleveldb-dev`.

  On macOS, plyvel builds against Homebrew's LevelDB but fails on import
  (`symbol not found ... leveldb10ComparatorE`), so run those four commands in the
  container (see [Using Postgres](#using-postgres)), which installs the extra;
  every other command runs natively.

Then, in a clone of this repo, `uv sync`. To use muckrake from another project,
add it as a dependency (`uv add muckrake`) and run `uv run muckrake` from that
project's root.

Configuration is through environment variables, read after loading the nearest
`.env` file from the current directory upward; `.env.example` is a commented
template, and [docs/env.md](docs/env.md) lists every variable.

## How it works

A project has a `datasets/` directory with one subdirectory per data source, each
holding a `config.yml` and a `crawler.py`. muckrake discovers datasets in
`./datasets/` under the current directory and in any `MUCKRAKE_DATASET_PATHS`.
Data moves through these stages:

1. **Crawl** (`muckrake crawl <name>`) runs the dataset's `crawl(dataset)`
   function, which emits FtM entities as statements. Each crawl records a row in
   `dataset_runs` and writes an immutable artifact under `MUCKRAKE_ARTIFACT_PATH`
   (default `data/artifacts/`); the latest successful or `partial` run is mirrored to
   `data/datasets/<name>/statements.pack.csv`. The artifact store never overwrites
   an artifact: if you reset the working database, start a new artifact
   directory too, or the reused run IDs make crawls fail.
2. **Extract** (`ner-extract`, `ner-review`, optional) splits text fields that
   name several entities at once into separate entity candidates for review.
3. **Load** (`muckrake load`) reads the statement packs, applies approved
   extraction candidates, and writes the statements into the working database.
4. **Deduplicate** (`xref`, `dedupe`, `dedupe-edges`) suggests, reviews and
   records which entities are the same, using
   [nomenklatura](https://github.com/opensanctions/nomenklatura)'s resolver.
5. **Release** (`release-build`, `release-publish`) snapshots the latest dataset
   runs into an immutable release, and publishes it into the separate
   **published database** that applications read.

There are two databases:

- The **working database** (`MUCKRAKE_DATABASE_URL`, default SQLite at
  `data/muckrake.db`) holds everything the pipeline produces and decides: crawl
  runs, loaded statements, the resolver, extraction candidates, releases, and the
  HTTP cache that `dataset.fetch_text/json/html` use (the `cache` table).
- The **published database** (`MUCKRAKE_PUBLISHED_DATABASE_URL`) holds only the
  current release's statements and resolver, for applications to read.
  `release-publish` refuses to run unless it is a different database from the
  working one. Never `load` directly into it.

The `add`, `get`, `search` and `update` commands read and edit single entities in
the working database, for building a graph by hand during an investigation.

Anything that uses FtM must `import muckrake` first: on import it merges any
schema extensions (from `./ftm_schema_ext/` or `MUCKRAKE_FTM_SCHEMA_PATHS`) into
the FtM model and points `FTM_MODEL_PATH` at the result.

## Guides

### Writing a crawler

At minimum a dataset is a `config.yml` (FtM dataset metadata; `name` is what you
pass to `muckrake crawl`) and a `crawler.py` defining `crawl(dataset)`. The
crawler creates entities with `dataset.make(schema)`, gives each a stable ID with
`dataset.make_id(...)` (pass `reg_nr=` and `register=` to use an
[org-id](https://org-id.guide/) identifier such as `GB-COH-01234567`), and writes
them with `dataset.emit(entity)`. See the
[FtM schema explorer](https://followthemoney.tech/explorer/schemata/) for schemata
and properties.

Fetch sources with `dataset.fetch_text`, `fetch_json` or `fetch_html` (cached in
the working database's `cache` table for `cache_days=N`) or `dataset.fetch_resource`
(downloaded to `data/datasets/<name>/resources/`, and downloaded again once older
than `cache_days=N`; without it the file is kept for ever, which suits a file whose
name changes with its content). Requests share a session that retries with
backoff; set `MUCKRAKE_HTTP_MIN_INTERVAL` to rate-limit each host. To re-run crawls
from an old cache while developing, set `MUCKRAKE_CACHE_MAX_AGE_DAYS`: it lengthens
every window to at least that many days, and never shortens one.

Give each entity the same ID on every run, from the source's own identifiers;
when an ID has to change, `dataset.rekey(old_id, new_id)` joins the two. See
[Stable entity IDs](https://github.com/openlobbying/idschemes/blob/main/docs/entity-ids.md),
in idschemes, with the identity policy it follows.

A crawler should crash on data it can't interpret rather than emit a guess.
[Strict crawling](docs/strict-crawling.md) describes how, and the helpers for it:
`dataset.audit_data(record, ignore=[...])` warns about every field a crawler left
unmapped in a record it popped fields from, and `dataset.assert_hash(source,
expected)` warns (or raises) when a source the crawler was fitted to by hand no
longer matches the hash of the version a maintainer reviewed.

#### Units of work and `--retry-failed`

A crawler can split its work into independently retryable units (one source file,
one page, one record) by wrapping each in `dataset.run_unit(key, func, *args)`. A
unit's statements reach the pack only if `func` returns. If it raises, the unit is
recorded as failed, nothing from it is emitted, and the crawl carries on. A crawl
that completes with failed units finishes as `partial`: its output is usable by
`load` and `release-build`, and the failures are counted by error type in the run's
stats and the end-of-crawl log. Errors outside a unit still fail the whole crawl.

Each run writes a `units.jsonl` ledger next to its pack, recording where every
succeeded unit sits in the pack. `uv run muckrake crawl <name> --retry-failed`
copies the units that succeeded in the dataset's latest crawl into a new run and
re-runs everything else. That covers both retrying failures (e.g. after a parser
fix) and resuming a crawl that crashed or was killed partway. Pack and ledger are
written in place under the run's artifact directory as the crawl goes, so even a
killed crawl leaves its completed units behind.

#### Completeness warnings

When a crawler knows its output is missing something (a pagination cap was hit,
an API returned fewer items than it reported, a linked file has gone), it records
it with `dataset.warn_incomplete(reason, **context)` rather than only logging it.
Keep `reason` a fixed phrase and put the specifics in `context`. The run finishes
as `partial`, the warnings are counted by reason in the end-of-crawl log and
listed in the run's stats, and warnings raised inside a unit are carried over by
`--retry-failed`. `release-build` logs every `partial` input and records what it's
missing (failed units and warnings by reason) in the release manifest.

Entities from `dataset.make` record two gaps of their own. A value its property
type can't interpret (a date like `31.02.2020`, a malformed URL, an unknown
country), which followthemoney drops without a word, is recorded as "value
rejected by its type". A value longer than its type's `max_length` (65,000
characters for text, 1,024 for strings), which a published database would refuse,
is dropped and recorded as "value too long for its type". Fix the mapping, or cut
the value yourself and record that. A crawler that deliberately uses a type as a
filter (keeping only the words of a field that parse as email addresses, say)
passes `strict=False` to `add` or `set`, and values the type rejects are then
dropped silently; over-long values are still recorded.

#### Dating records with observations

A statement's `first_seen` is the first crawl that emitted it, keyed on its
statement ID: it resets when an entity's ID recipe or a value's cleaning changes,
and a record already in the source before the first crawl gets that crawl's date
as if it were new. For sources that publish no dates (a list that drops entries
silently, a register that never says when an officer changed), date records by
the source's own record ID instead:

- `dataset.observe_item(key)` returns when the record `key` was first seen;
- `dataset.observe_content(key, checksum)` returns when it was first seen with its
  current content. Compute `checksum` the same way on every run (e.g. a SHA-1 of
  the record's fields), or every record looks changed.

```python
import hashlib


def crawl(dataset):
    for row in fetch_ban_list(dataset):  # a list that never says when it changed
        company = dataset.make("Company")
        company.id = dataset.make_id(row["company"])
        company.add("name", row["company"])
        ban = dataset.make("Sanction")
        ban.id = dataset.make_id("ban", row["number"])
        ban.add("entity", company)
        ban.add("reason", row["reason"])
        listed = dataset.observe_item(row["number"])
        if listed is not None:
            ban.add("listingDate", listed.date())
        checksum = hashlib.sha1(repr(sorted(row.items())).encode()).hexdigest()
        changed = dataset.observe_content(row["number"], checksum)
        if changed is not None:
            ban.add("modifiedAt", changed.date())
        dataset.emit(company)
        dataset.emit(ban)
```

Both return a naive UTC `datetime`, the crawl's run time when the record (or its
content) is new. The dataset's first observation sets its baseline: a record seen
then was already there before we looked, so they return `None` (unknown), never
the baseline's date. Content that changes A → B → A dates from the second A.
`key` is the source's ID, never the FtM entity ID. Observations live in the
working database's `observations` table, so `crawl --clear` keeps them.

Pass `seen=` to replay archived snapshots (Wayback captures, old register files)
at their own dates, oldest first: the baseline is then the earliest snapshot. A
crawler can replay its whole archive on every run, as replaying history already
recorded changes nothing and returns the same dates. An observation that
contradicts the record (older than the baseline, or another content at a time
already recorded) raises; to add history older than what's recorded, delete the
dataset's rows (`DELETE FROM observations WHERE dataset = '<name>'`) and replay it
all.

Observations made in a unit that fails are dropped, like its statements, so
`--retry-failed` observes them when it re-runs the unit. Those from completed
units are kept even if the crawl later crashes, as the pack keeps them for
`--retry-failed`; they're committed when the crawl ends, so a killed crawl keeps
none. If the dataset's very first run has failed units, the baseline misses their
records, and the retry dates them as new.

### Entity extraction (NER)

Source data often packs several entities into one field, such as a list of
meeting attendees in one cell. `ner-extract` sends such texts to a splitter (a
deterministic `delimiter` splitter, or an LLM via OpenRouter or Anthropic) and
stores the result as candidates in the working database; `ner-review` approves or
rejects them, and only approved candidates are applied by `load`, `xref` and
`release-build`. `ner-export` and `ner-import` keep candidates outside the
database, so paid LLM results survive a lost database.

```bash
uv run muckrake ner-extract <dataset> --extractor llm --limit 50
uv run muckrake ner-review
```

`--extractor llm` needs `LLM_MODEL` with a provider prefix
(`openrouter:<model>` or `anthropic:<model>`) and the matching API key. See the
[NER docs](src/muckrake/extract/ner/README.md).

### Deduplication

```bash
uv run muckrake xref          # suggest pairs of entities that may be the same
uv run muckrake dedupe        # review the suggestions in a terminal UI
uv run muckrake dedupe-edges  # merge duplicate relationship edges (--schema), no review step
```

Decisions are stored in the resolver table in the working database and applied
when a release is published. `xref` considers at most 50,000 candidate pairs per
run (`--limit`), across every dataset or the ones named (`xref <names...>`). Its
blocking index runs in DuckDB, which takes about 80% of RAM unless capped: pass
`--memory <MB>` or set `NOMENKLATURA_DUCKDB_MEMORY`. Set `MUCKRAKE_PROFILE_URL` to
show a link to each entity in your
own application in the review UI. These commands, and `export`, need LevelDB (see
[Installation](#installation)). muckrake also provides the backend for a
multi-user web review UI, which an application can build on; see the
[dedupe docs](src/muckrake/dedupe/README.md).

### Releases and publishing

```bash
uv run muckrake release-build                      # every discovered dataset
uv run muckrake release-build <dataset> <dataset>  # or just these
uv run muckrake release-list
uv run muckrake release-publish <release-id>
```

`release-build` takes the latest successful (or `partial`) run of each dataset
and fails if any dataset has none, so name the datasets you want when some have
never been crawled. Set `MUCKRAKE_PUBLISHED_DATABASE_URL` to a separate database
before publishing.

A release is its input runs: unless an approved NER split changes their
statements, it stores no pack of its own, and `release-publish` reads the runs'
packs one after the other. `artifact-prune` keeps the inputs of every release it
keeps, so they're there to publish; a release whose input pack was deleted can't
be published. A release with NER splits writes its own pack.

#### Release checks: assertions and references

Before storing a release, `release-build` checks each dataset's statements against
the `assertions:` block of its `config.yml`, in the shape of zavod's
[data assertions](https://github.com/opensanctions/opensanctions/blob/9d55eace7e21cc3d2b7052fa16e25f339cc5f8ad/zavod/docs/metadata.md). A
failed `min` fails the build, naming the dataset, the metric, and the expected and
actual values; a failed `max` logs a warning. The block goes at the top level of
`config.yml` (or inside its `dataset:` block); an unknown bound, metric, schema,
property or country is an error, so a typo never switches a check off.

```yaml
assertions:
  min:
    entity_count: 8000             # all entities, of any schema
    schema_entities:
      Company: 4000                # entities of exactly this schema
      Directorship: 3000
    country_entities:
      gb: 4000                     # entities with this country in any country-typed property
    countries: 1                   # distinct countries
    entities_with_prop:
      Company:
        registrationNumber: 3500   # Companies with the property set
    property_fill_rate:
      Company:
        incorporationDate: 0.9     # share of Companies with it set, 0 to 1
  max:
    schema_entities:
      Company: 10000
```

Set bounds from a healthy run you understand: a `min` about 80% of its value, a
`max` about twice it. When a bound fails, explain the run before you move the bound.
If the change is real, move it outward from the new value by the same rule;
if you can't explain it, fix the crawler or the source access instead. Fill rates
take a small margin rather than the 80%/2x rule. A fill rate for a schema the
dataset doesn't emit at all is skipped (leave that to `schema_entities`). Unlike
zavod, `entity_count`, `schema_entities` and the country metrics count every
entity, not only `Thing`s, so relationships such as `Directorship` can be bounded.

To build anyway, pass `--allow-failed-assertions <dataset>` (repeat it for more
datasets). The manifest lists the override under `overrides`, with the `min`
assertions it let through.

A dataset needs a `succeeded` or `partial` run to be in a release, or the build
fails naming it; `--exclude <dataset>` leaves it out instead. A `partial` run
can also be held to a floor: `min_unit_success: 0.9` in its `config.yml` (at
the top level or in `dataset:`) fails the build when fewer than 90% of the run's
units succeeded or were carried over, unless you pass `--allow-incomplete
<dataset>`. Each exclusion and override is in the manifest's `overrides`, and a
partial run's share is in its `incomplete` entry (`unit_success`).

`release-build` also checks every entity reference (an entity-typed property, such
as `Ownership:asset`) against the whole release, using the working database's
resolver, which `release-publish` copies: a reference to an ID merged into an
entity in the release resolves. It warns about references that point at no entity
in the release, and at entities outside the property's range (an `Ownership:asset`
pointing at a `Person`, not an `Asset`). These don't fail the build.

Each dataset's entry in the release manifest records its `entity_count`, its
assertion results (`bound`, `metric`, the schema, property or country, `threshold`,
`value` and `passed`) and its `references`: how many were checked, then the
`dangling` and `out_of_range` ones, counted by property (as written in the pack,
e.g. `Ownership:asset`) and target schema, with up to five `source -> target`
examples each.

The checks run in DuckDB over the release's packs, in the build's temporary directory
under the artifact store (`<MUCKRAKE_ARTIFACT_PATH>/tmp/`), and spill to disk past
DuckDB's memory limit. Without `NOMENKLATURA_DUCKDB_MEMORY` (MB) and
`NOMENKLATURA_DUCKDB_THREADS`, DuckDB may use about 80% of RAM and a thread per
core; set them in the shell or in `.env`.

`load` is atomic: every dataset in it is cleared and reloaded in a single
transaction, so a load that fails partway leaves the previously loaded statements
in place. On Postgres it sends the packs to `COPY` and derives the rows in SQL,
as publishing does; on SQLite it writes them in batches. `load <dataset>` fails
when the dataset doesn't exist or has no statements pack, which usually means its
crawl produced nothing. `load` without a name skips a dataset with no pack
(configured but never crawled) with a warning, and keeps its loaded statements.
`load <dataset> --run-id N` loads a specific immutable crawl run instead of the
latest.

Publishing writes the release's statements in a single transaction, so readers
keep seeing the previous release until it commits, and a failure leaves the
previous statements in place. On Postgres, the release is loaded with `COPY` into
a new statement table, indexed and given its own search view, then swapped in with
renames, so readers only wait for the swap; a release of 30M statements publishes
in under 10 minutes (see [settings for large releases](#settings-for-large-releases)).
On SQLite, the published statements are cleared and rewritten row by row. One
caveat: the resolver (deduplication decisions) is copied from the working database
first, in its own transaction, so a publish that fails after that step leaves the
previous statements with the current resolver.

### What a run produced

A crawl that finishes `succeeded` or `partial` counts what its pack holds, in
DuckDB: entities in all, by schema and by country, and the entities of each
schema with each property. They go in the run's stats (`statistics`) and its
manifest. It also compares each entity with the previous usable run's, by a hash
of its statements (not of when they were seen), and stores the entities added,
changed or gone as the run's `delta` artifact, `delta.jsonl`:

```json
{"op":"MOD","entity_id":"st-b4f1…","schema":"Company"}
```

with the counts in the stats (`delta: {"ADD": 1, "MOD": 1, "DEL": 1}`). A
dataset's first run lists every entity as added. If the counting fails (DuckDB
out of memory, say), the run keeps its status and records `statistics_error`.
DuckDB uses `NOMENKLATURA_DUCKDB_MEMORY` (1 GB if unset, so it doesn't compete with
the crawl for memory) and `NOMENKLATURA_DUCKDB_THREADS`.

### Deleting old artifacts

Every crawl keeps its statements pack, unit ledger, entity delta and manifest under
`MUCKRAKE_ARTIFACT_PATH`, and a release with NER splits another pack, so the
directory grows with each run. `artifact-prune` deletes the artifacts nothing needs any more:

```bash
uv run muckrake artifact-prune                    # list what it would delete
uv run muckrake artifact-prune --yes              # delete it
uv run muckrake -v artifact-prune --keep-runs 1   # and log why each run is kept
```

It keeps the published release, any release still building and the
`--keep-releases` latest built ones (default 2), and every run those releases
were built from. Of each dataset it keeps the `--keep-runs` latest runs
(default 3), and, whatever their age, the latest successful or `partial` run
(what `release-build` takes), the run the next crawl reads `first_seen` dates
from, the latest crawl (for `--retry-failed`) and any run still marked
`running`. Each run records the machine and process running it: before a crawl
starts, and before `artifact-prune` plans, a run still marked `running` whose
process is gone from this machine is marked `failed`, and the pack and unit
ledger it left are recorded, so `--retry-failed` and later prunes treat it as any
failed crawl. A run started on another machine or container (whose host name
differs), or before muckrake recorded the process, can't be checked: those are
listed for you to check. Without `--yes` it only lists what it would delete
and how much space that frees. It deletes only files recorded in the working
database: the runs and releases stay there, with their artifacts marked
deleted, so `load --run-id` and `release-publish` of a pruned one fail with "has
no statements artifact".

### Measuring the pipeline

`crawl`, `release-build` and `release-publish` time each of their phases and log
them with `-v` (`release-publish 3: insert took 20.1 s (0.0 s CPU)`). The CPU time
is muckrake's own process, so a phase whose wall time is far above its CPU time
was waiting on the database or the disk. The timings are kept too, under
`timings` in `stats_json`: per crawl run in `dataset_runs`, and per release in
`releases`, under `build` and `publish` (`built_at` records when the build
finished). On Postgres, for example:

```sql
SELECT id, built_at, published_at,
       stats_json::json -> 'timings' -> 'publish' -> 'insert' ->> 'seconds' AS insert_s
FROM releases ORDER BY id DESC;
```

| Step | Phases |
|---|---|
| `crawl` | `load_timestamps` (reading the previous run's `first_seen`), `crawler`, `statistics` (counts and the entity delta, in DuckDB), `record_artifacts` (hashing), `copy_output` |
| `release-build` | `ner_plan`, `write_pack`, `checks` (assertions and references), `store_pack` |
| `release-publish`, Postgres | `copy_resolver`, `copy` (parsing the pack and `COPY`), `insert` (deduplicating and sorting into the new table), `indexes` (the primary key and nomenklatura's indexes, built after the rows are in), `identifier_index`, `search_view`, `analyze`, `swap`, `commit` |
| `release-publish`, SQLite | `copy_resolver`, `write`, `search_view` |

For a corpus of a chosen size without a project's data, the
[`bench` example dataset](examples/bench_dataset/crawler.py) generates one, the
same on every run. Its size is set by `BENCH_COMPANIES` (about 34 statements a
company):

```bash
export MUCKRAKE_DATASET_PATHS=examples
BENCH_COMPANIES=300000 uv run muckrake -v crawl bench   # about 10M statements
uv run muckrake -v release-build bench
uv run muckrake -v release-publish <release-id>
```

### Using Postgres

SQLite is the default and needs no setup. For larger datasets, run Postgres with
the bundled compose file (Postgres 18 on host port **5433**; an init script
creates the `muckrake` and `muckrake_published` databases):

```bash
docker compose up -d db
```

and set, in `.env`:

```bash
MUCKRAKE_DATABASE_URL=postgresql://muckrake:muckrake@localhost:5433/muckrake
MUCKRAKE_PUBLISHED_DATABASE_URL=postgresql://muckrake:muckrake@localhost:5433/muckrake_published
```

The compose file also has a CLI runner with LevelDB built in:
`docker compose run --rm muckrake <command>` is the container equivalent of
`uv run muckrake <command>`. It bind-mounts this repository at `/work` (its
working directory, so `datasets/`, `data/` and `.env` come from the host) and uses
the compose Postgres databases, so run the whole pipeline through it rather than
mixing it with a native SQLite setup.

#### Settings for large releases

Postgres's default settings are enough for `release-publish`, which fills its new
table before indexing it. A few settings save another 10–15% and, with
`wal_level=minimal`, 12 GB of disk writes per 30M statements. Timings on a generated
30M-statement corpus (12 cores, 11 GB of RAM, an SSD), from `scripts/bench.py`:

| Settings | `release-publish` | WAL written |
|---|---|---|
| Postgres defaults | 545 s | 12 GB |
| the settings below | 492 s | 12 GB |
| the settings below and `wal_level=minimal` | 464 s | none |

```
shared_buffers=1GB                  # about a quarter of the RAM
maintenance_work_mem=1GB            # index builds sort in memory
work_mem=256MB                      # the insert's sort; less on a busy shared server
max_wal_size=16GB                   # fewer checkpoints during the publish
checkpoint_timeout=30min
max_parallel_maintenance_workers=4  # parallel index builds
```

With `wal_level=minimal` and `max_wal_senders=0`, Postgres doesn't write a table
that was created and filled in the same transaction to the WAL, and that is how
`release-publish` builds its table. Use it only on a server without replication or
WAL archiving (point-in-time recovery); `pg_dump` backups still work. In a compose
file, pass the settings to the server as arguments:
`command: ["postgres", "-c", "shared_buffers=1GB", ...]`.
