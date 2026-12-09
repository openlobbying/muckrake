# Changelog

All notable changes to muckrake are recorded here. Versions follow
[semantic versioning](https://semver.org/); while muckrake is below 1.0, a minor
version can change behaviour.

## [Unreleased]

### Added

- `xref --unique-identifier PROP[=PATTERN]` decides pairs on identifiers before
  scoring them: two entities with different values (and none in common) aren't
  suggested, and with `--merge-identical` two sharing a value are merged by
  `muckrake/xref-logic`. `--discount-internal` exposes the factor applied to pairs
  within one dataset ([#106](https://github.com/openlobbying/muckrake/issues/106)).
- `xref --memory <MB>` caps the DuckDB blocking index, which otherwise takes about
  80% of RAM before spilling to disk. Without it, `NOMENKLATURA_DUCKDB_MEMORY`
  applies; `xref` logs the limit, and warns when there is none.
  `NOMENKLATURA_DUCKDB_MEMORY` and `NOMENKLATURA_DUCKDB_THREADS` are now listed in
  `docs/env.md` ([#102](https://github.com/openlobbying/muckrake/issues/102)).
- `xref <names...>` loads only the named datasets, and prunes stale suggestions
  against them. A configured dataset that has never been crawled no longer has to
  stop the prune: leave it out
  ([#134](https://github.com/openlobbying/muckrake/issues/134)).
- `dedupe-edges --schema <name>` deduplicates relationships other than
  `Representation` (`Employment`, `Membership`, `Directorship`…), repeatable; the
  default is still `Representation`. A schema that isn't a relationship is
  refused ([#9](https://github.com/openlobbying/muckrake/issues/9)).
- Statements that an approved NER split creates or rewrites carry how it was
  decided as their `origin`: `ner:automatic`, `ner:model` or `ner:human`
  ([#77](https://github.com/openlobbying/muckrake/issues/77)).
- `min_unit_success` in a dataset's config sets the share of a `partial` run's
  units that must succeed for `release-build` to take it; below it the build
  fails, unless `--allow-incomplete <dataset>`. `--exclude <dataset>` leaves a
  dataset out of a release. The manifest records both, and each partial input's
  `unit_success` ([#52](https://github.com/openlobbying/muckrake/issues/52)).
- Each usable crawl records statistics about its output (entities by schema and
  by country, entities with each property) in its stats and manifest, and an
  entity delta against the previous usable run (`ADD`/`MOD`/`DEL` per entity)
  as a `delta.jsonl` artifact, with its counts in the stats. Both are computed in
  DuckDB, in a new `statistics` phase
  ([#110](https://github.com/openlobbying/muckrake/issues/110)).
- `dataset.fetch_resource` and `fetch_file` take `cache_days`: a file older than
  that is downloaded again. Without it, a file is kept for ever, as before, so
  pass it wherever a URL's content changes
  ([#41](https://github.com/openlobbying/muckrake/issues/41)).
- `MUCKRAKE_CACHE_MAX_AGE_DAYS` lengthens every fetcher's `cache_days` to at least
  that many days, to re-run crawls from an old cache while developing. It never
  shortens a window or caches what a crawler doesn't
  ([#39](https://github.com/openlobbying/muckrake/issues/39)).
- `dataset.rekey(old_id, new_id)` joins an entity's old ID to its new one when a
  crawler's ID recipe changes, with a positive judgement by `muckrake/rekey`, and
  `docs/entity-ids.md` says how to keep IDs stable
  ([#107](https://github.com/openlobbying/muckrake/issues/107)).
- `type.<type name>` lookups in a dataset's `config.yml` are applied to every
  value added to an entity from `dataset.make`, before cleaning, as in zavod. The
  statements they give have `origin="lookup"` and the source's value as
  `original_value`; a value mapped to nothing is dropped without a warning
  ([#117](https://github.com/openlobbying/muckrake/issues/117)).

### Changed

- muckrake depends on `idschemes` (`>=0.4.0`), the new name of `org-id`, and
  ranks resolver IDs with its `weight()`: org-ids, then hashed personal numbers,
  Wikidata QIDs, `NK-` IDs and the rest. Only the org-id weight moves (4 to 5),
  so no canonical ID changes. `make_id(reg_nr=..., register="MD-IDNP")` now
  raises rather than putting a personal number in an ID
  ([idschemes#6](https://github.com/openlobbying/idschemes/issues/6)).
- plyvel is an optional extra, `muckrake[leveldb]`, needed only by `xref`,
  `dedupe`, `dedupe-edges` and `export`, which say so when it's missing. Installing
  muckrake no longer needs the LevelDB headers. A project that runs those
  commands adds the extra to its dependency
  ([#54](https://github.com/openlobbying/muckrake/issues/54)).
- `release-build` names every dataset it can't build from at once (no usable
  run, or below its floor), instead of stopping at the first.
- `load` on Postgres sends the packs to `COPY` and derives the rows in SQL, as
  `release-publish` does (the shared code is now `muckrake.packcopy`), instead of
  upserting them in batches from Python. When the datasets loaded are most of the
  table, it builds the table aside and swaps it in, indexing it once: reloading a
  12.4M-statement dataset took 185 s instead of 40 minutes
  ([#94](https://github.com/openlobbying/muckrake/issues/94)).
- A release without NER splits stores no pack of its own: `release-build` checks
  its input runs' packs in place, and `release-publish` reads them one after the
  other. Each release used to store another full copy of its inputs (6.7 GB a
  release for one project). A release with NER splits still writes its pack
  ([#92](https://github.com/openlobbying/muckrake/issues/92)).
- `release-publish` on Postgres streams the release pack's bytes into `COPY` and
  derives the published columns in SQL, instead of parsing every statement in
  Python. On 12.4M statements, the publish took 143 s instead of 211 s, and its
  own CPU time fell from 91 s to 6 s; the published rows are identical
  ([#91](https://github.com/openlobbying/muckrake/issues/91)).
- `load <dataset>` fails when the dataset doesn't exist or has no statements pack,
  instead of logging and exiting 0. `load` without a name still skips datasets
  without a pack, with a warning
  ([#29](https://github.com/openlobbying/muckrake/issues/29)).

### Removed

- `crawl` no longer quiets its loggers for a dataset named `meetings`, the last
  project-specific code in muckrake
  ([#53](https://github.com/openlobbying/muckrake/issues/53)).

### Fixed

- `resolver-import` no longer gives a cluster a second `NK-` ID when xref has
  already rebuilt it here under another one: the file's ID stands for the
  cluster here, and its judgements are made against the ID here
  ([#101](https://github.com/openlobbying/muckrake/issues/101)).
- `dedupe-edges` compares each edge with the latest end date of the edges chained
  before it, not only the last one's, so an edge inside a longer one is merged
  ([#149](https://github.com/openlobbying/muckrake/issues/149)).
- `dedupe-edges` reads edges as crawled rather than merged by earlier runs, so an
  edge crawled later joins the cluster it follows on from, as it would in a single
  run. Its log and `--dry-run` count only new merges
  ([#149](https://github.com/openlobbying/muckrake/issues/149)).
- `dedupe-edges` merges two open-ended edges with the same start date, as it already
  did an open-ended and a closed one
  ([#150](https://github.com/openlobbying/muckrake/issues/150)).
- The cluster web review no longer replaces a judgement made elsewhere (the
  `dedupe` TUI, an import, xref) while the cluster was locked: judging such a
  pair is refused, and the reviewer's queue drops it, as the pair review does
  ([#151](https://github.com/openlobbying/muckrake/issues/151)).
- An approved NER split applies only to the dataset it was approved for. It used
  to rewrite the same text in every dataset's statements at `load`, `xref` and
  `release-build` ([#26](https://github.com/openlobbying/muckrake/issues/26)).
- A crawl killed outright (the OOM killer, `kill -9`) no longer stays `running`
  for good. Runs record their host and process ID (new `host` and `pid` columns
  on `dataset_runs`, added on start-up), and `crawl` and `artifact-prune` mark a
  run whose process is gone from this machine `failed`, recording the pack and
  unit ledger it left so `artifact-prune` can delete them later
  ([#127](https://github.com/openlobbying/muckrake/issues/127)).
- On SQLite, `dataset_runs` and `releases` use `AUTOINCREMENT`, so deleting the
  latest run or release no longer hands its ID, and its artifact keys, to the next
  one. Existing SQLite tables are rebuilt on start-up
  ([#128](https://github.com/openlobbying/muckrake/issues/128)).
- A failed `fetch_resource` download no longer leaves a truncated file that later
  crawls take for the whole one: the file is written beside its place and moved
  in when complete.
- `import muckrake` with schema extensions no longer leaves a new
  `muckrake-ftm-model-*` directory in the temporary directory each time: the
  merged model goes in one named after a hash of its files, made once and reused
  ([#143](https://github.com/openlobbying/muckrake/issues/143)). Directories left
  by earlier versions can be deleted.
- `.env` is loaded when `muckrake` is imported, before followthemoney and
  nomenklatura read their settings, so `NOMENKLATURA_*` variables (such as
  `NOMENKLATURA_DUCKDB_MEMORY`) and `MUCKRAKE_FTM_SCHEMA_PATHS` set there now take
  effect ([#119](https://github.com/openlobbying/muckrake/issues/119)).
- `Dataset.run_time` no longer uses the deprecated `datetime.utcnow()`, which
  warned once per dataset made. The value is the same naive UTC time
  ([#144](https://github.com/openlobbying/muckrake/issues/144)).

## [0.7.0] - 2026-12-02

Crawler checks, observations, release assertions, artifact pruning, and faster
release-build and publish. Two changes can alter what an existing project sees:
entities from `Dataset.make` now report values their type rejects or that are too
long, so a crawler that passed until now may finish `partial`; and the artifact
store refuses to overwrite a key, so a reset working database with a kept
`MUCKRAKE_ARTIFACT_PATH` fails a crawl or `release-build` instead of overwriting
old packs. New columns and the `observations` table are added to existing
databases on start-up.

### Added

- An example `bench` dataset (`examples/bench_dataset/`) that generates a corpus of
  `BENCH_COMPANIES` companies (about 34 statements each), the same on every run, to
  benchmark the pipeline without a project's data.
- `scripts/bench.py` runs `crawl`, `release-build` and `release-publish` on the bench
  dataset (or on a project's packs) and reports each step's wall and CPU time, peak
  memory, Postgres WAL, temp files and checkpoints, its phases and the slowest
  statements (`pg_stat_statements`), as Markdown.
- Observations: `dataset.observe_item(key)` and `dataset.observe_content(key,
  checksum)` return when a source record, or its current content, was first
  seen, keyed on the source's own record ID rather than on statement IDs. Records
  already in the source at the dataset's first observation return `None`;
  content that changes A → B → A dates from the second A; `seen=` replays
  archived snapshots oldest first. They're kept in a new `observations` table in
  the working database, which `init_database` adds to existing databases; a failed
  unit's observations are dropped
  ([Observations: date records by when their source ID or content was first seen](https://github.com/openlobbying/muckrake/issues/108)).
- `release-build` checks each dataset against an `assertions:` block in its
  `config.yml`, in zavod's shape (`min`/`max` on `entity_count`,
  `schema_entities`, `country_entities`, `countries`, `entities_with_prop` and
  `property_fill_rate`). A failed `min` fails the build unless
  `--allow-failed-assertions <dataset>` is passed; a failed `max` warns. It also
  counts entity references that point at no entity in the release, or at one
  outside the property's range, and warns about them. The release manifest
  records each dataset's entity count, assertion results, reference counts with
  examples, and any override
  ([release-build: dataset assertions and reference checks](https://github.com/openlobbying/muckrake/issues/104)).
- `Dataset.audit_data(record, ignore=[...])` records an "unmapped source field"
  completeness warning for every non-empty field a crawler left in a record after
  popping the ones it mapped (dotted paths for nested records).
  `Dataset.assert_hash(source, expected)` compares the SHA-256 of text, bytes, a
  file or an lxml element (optionally its text only) with the hash of a reviewed
  version, and records a "source changed" warning, or raises `SourceChanged` with
  `raise_exc=True`. `muckrake.strict.content_hash` computes the hash. A new guide,
  [docs/strict-crawling.md](docs/strict-crawling.md), describes how to use them
  ([Crawler helpers: audit unmapped source fields, and detect source changes](https://github.com/openlobbying/muckrake/issues/109)).
- `artifact-prune` deletes the artifacts (packs, unit ledgers, manifests) of
  dataset runs and releases that nothing needs any more. It only lists them,
  with the space they take, unless given `--yes`. It keeps the published
  release, releases still building, the `--keep-releases` latest built ones
  (default 2) and every run they were built from. Of each dataset it keeps the
  `--keep-runs` latest runs (default 3), the latest successful or `partial`
  run, the run the next crawl takes `first_seen` dates from, the latest crawl
  (for `--retry-failed`) and runs still marked `running`. Runs and releases stay
  in the database. `dataset_run_artifacts` and `release_artifacts` gain a
  `deleted_at` column (added to existing databases on start-up), and the readers
  of run and release artifacts skip deleted ones
  ([Artifact retention and compression](https://github.com/openlobbying/muckrake/issues/93)).

### Changed

- `release-build` copies the datasets' packs into the release pack byte for byte when
  there are no NER replacements to apply, instead of parsing and writing every statement
  again, and doesn't read the packs for an NER plan when no candidate is approved. It
  checks each pack's header, and fails on a pack that doesn't end in a newline. Publishing
  deduplicates and skips unknown properties as before, so the published data is the same.
  `load` and `dedupe` skip the NER pass without candidates too. On a generated
  30M-statement corpus, `release-build` took 13 s instead of 270 s (see #83).
- `release-build` writes the release pack in a temporary directory inside the artifact
  store and moves it into place, instead of writing it to the system's temporary directory
  (which may be a small RAM disk) and copying it (#80).
- `load` on Postgres runs `ANALYZE` on the statement table after reloading, so xref and
  dedupe plan their queries on fresh statistics. Autovacuum reclaims the rows a reload
  replaced.
- `release-publish` on Postgres fills the new `statement` table before it has a primary
  key or indexes and builds them afterwards, and deduplicates and orders the rows in one
  sort instead of two. On a generated 30M-statement corpus with Postgres's default
  settings, publishing took 545 s instead of 4,288 s and wrote 12 GB of WAL instead of
  157 GB (see #83). The phase that builds them is timed as `indexes`.
- `release-publish` on Postgres runs `ANALYZE` on the new `statement` table and search
  view before swapping them in, so the planner has statistics from the first query (#80).
- `crawl`, `release-build` and `release-publish` time each of their phases, with wall and
  CPU time, and log them with `-v`. Crawl runs keep their timings under `timings` in
  `stats_json`. Releases have a new `stats_json` column, which keeps them under `build`
  and `publish`, and a `built_at` column, because publishing moves `finished_at` on.
  `init_database` adds both columns to an existing `releases` table. On Postgres,
  `release-publish` commits its transaction explicitly so the commit is timed apart from
  the build.
- Entities from `Dataset.make` are `CrawlEntity`s, which report the values they
  drop instead of losing them silently. A value its property type rejects (a
  date like `31.02.2020`, a malformed URL) is recorded with `warn_incomplete` as
  "value rejected by its type", and a value longer than its type's `max_length`
  is dropped and recorded as "value too long for its type", at crawl time rather
  than as a failed publish. Either makes the run `partial`, so a crawler that
  passed until now may finish `partial`. `add(..., strict=False)` and
  `set(..., strict=False)` drop rejected values silently, for crawlers that use a
  type as a filter
  ([Log values that followthemoney's cleaning rejects](https://github.com/openlobbying/muckrake/issues/105)).
- The artifact store refuses to write a storage key that already holds an
  artifact, even with the same content, and raises `ArtifactExistsError`
  (a `FileExistsError`). Artifacts were immutable only because keys come from
  fresh run and release IDs, so a reused ID silently overwrote another run's or
  release's pack. That happens when the working database is reset but
  `MUCKRAKE_ARTIFACT_PATH` is kept, or, on SQLite, when the latest
  `dataset_runs` or `releases` row is deleted and its ID handed out again. A
  crawl or `release-build` that hits a taken key now fails, and its run or
  release is marked `failed`. Writes are exclusive creates, and a write that
  fails part-way removes its partial file
  ([LocalArtifactStore does not enforce artifact immutability](https://github.com/openlobbying/muckrake/issues/28)).

### Fixed

- Search results that tie (entities with the same name) come back in a fixed
  order, by ID. Each query ordered them differently, so paging through a search
  repeated some results and skipped others.

## [0.6.1] - 2026-12-02

Fixes to `resolver-import`, `resolver-export` and xref's pruning, which shipped
in 0.6.0. One API change: `import_judgements` returns an `ImportResult` of
`imported`, `kept` and `blocked` instead of an `(imported, skipped)` pair, so
code that unpacks two values needs changing.

### Fixed

- `resolver-import` no longer merges across a decision. Each merge in the file
  is checked against the clusters here, grown by the merges imported before it,
  and against the negative and unsure judgements here and in the file. 0.6.0
  checked each merge alone, so two merges in the file joined by a merge here
  could cross a negative here, and an imported negative could end up inside a
  cluster the same import made
  ([Fix resolver-import's conflict checks and xref's prune, from Nicu's reviews](https://github.com/openlobbying/muckrake/issues/99)).
- `resolver-export` without `--all` also writes the automatic merges of every
  cluster a person's judgement touches. A person judging against a cluster
  xref made judges against its `NK-` ID, which only xref's edges defined, so
  the judgement was lost after a restore and a new xref run.
- `resolver-import` imports a negative or unsure judgement against a canonical
  ID only if that cluster is here or comes with the import, so a judgement
  never points at a cluster that doesn't exist.
- `resolver-import` counts what it blocks (merges that would join entities kept
  apart, and judgements against a cluster that isn't here) apart from pairs
  already judged here, and logs each. `import_judgements`
  returns an `ImportResult` of `imported`, `kept` and `blocked`.
- A suggestion that an import replaces is soft-deleted at the time of the
  import, not at the imported judgement's original time.
- `xref` prunes only its own (`muckrake/xref`) suggestions, so another user's
  (an enricher's, against IDs from no pack) are kept. It keeps suggestions
  against a cluster's older canonical IDs, and it prunes nothing unless every
  dataset has a pack: one missing pack (or running outside the project, with
  none found) would otherwise prune every suggestion involving that dataset. It
  warns about each dataset that has no pack.
- `xref` closes its LevelDB store when it finishes, so a second run in the same
  process can open it.

## [0.6.0] - 2026-11-29

Tools to measure NER precision, backups of dedupe judgements, and xref fixes for
a full corpus. A minor version: `review_candidate()` needs a `reviewer`,
`ner-review` records who reviews, nameless NER fragments get new IDs at the next
`load`, and `ner_candidates` gains four columns.

### Changed

- `release-publish` writes Postgres's `statement` table in `canonical_id` order, so an
  entity's statements share a few pages instead of being spread over the whole table in
  statement-ID order. Reading an entity from a large release no longer takes a disk read
  per statement. Publishing sorts the release once more.
- The `ner-review` screen is rebuilt. Entities are in a table you move through
  with the arrow keys, with references shown as the entity they point to. Every
  edit happens on the screen, with no external editor: `Enter` edits an entity in
  a form, `a` adds one, `d` deletes one and the references to it, `s` splits one
  into a Person, a body and an Employment (`Ctrl+T` moves the text after the
  cursor into the body's name), and `e` edits the JSON with checks as you type. `z` undoes the last decision, and a progress line shows your place
  and, for a sample, its running counts, split by reviewer once more than one
  has decided. The prompt review used without a
  terminal still opens `$EDITOR` for `e`.
- `ner-review` records who is reviewing: `--reviewer NAME`, or `MUCKRAKE_REVIEWER`, or the
  login name (`root` is refused). It no longer records every person as `muckrake/ner-review`.
  Reviewer names give the kind of decision: `muckrake/auto` is automatic, `model:<name>` is a
  model, and any other name is a person. `review_kind()` reads them, and `sample_results()`
  adds a `by_kind` breakdown. `review_candidate()` now needs a `reviewer`.

### Added

- `resolver-export PATH` and `resolver-import PATH` save and restore the resolver's
  judgements, as `ner-export` and `ner-import` do for NER decisions: a person's judgements
  by default, every judgement with `--all`, never suggestions (`.gz` to compress). Import
  never overrides a decision already in the database.
- `ner-review --sample N` reviews a sample of N random candidates that `--auto`
  approved, so the precision of its splits can be measured. N is the sample's
  size: only enough candidates to reach it are drawn, so running the same
  command again resumes the review. With `--rejected` it samples the candidates `--auto` rejected
  instead, to measure how often a composite name was left whole. After the
  review it prints the pool's counts; `sample_results` returns them for both
  pools, with approvals split into unedited and edited, so a corrected split
  isn't counted as right. `ner_candidates` gains nullable `sampled_at` and
  `sampled_status` columns.
- The review UI records when a reviewer saves an edited extraction, in a new
  nullable `ner_candidates.edited_at` column, and keeps the extraction from
  before the first edit in `original_extraction_json`.
- `sample_results` also breaks each pool's counts down by reviewer, under
  `by_reviewer`, so decisions by a person and by a model are reported apart; the
  pool's own counts stay the totals. The command prints a line per reviewer.
- `sample_results` also counts per entity (checked, kept, removed, added),
  comparing an edited extraction with its original, so the accuracy of the
  extracted entities can be measured as well as that of whole splits.
  Candidates edited before originals were kept count per split only, as
  `edited_without_original`.
- `init_database` adds the four new columns to existing tables, and
  `ner-export` / `ner-import` carry them (older exports import with them unset).

### Fixed

- `xref` builds its blocking index from empty on every run. nomenklatura keeps an index
  folder's stopwords and filtered entries from the run that created them, so a reused
  `data/xref-index/` blocked on the entities of its first run, and one left by an older
  nomenklatura failed with `Table with name token_stats does not exist`.
- `init_database` and `xref` add any index nomenklatura declares for the `resolver` and
  `statement` tables that the database lacks, read from nomenklatura's own table
  definitions. nomenklatura only creates a missing table, so tables made by an older
  version lacked the indexes added since: the resolver's `created_at`, `deleted_at` and
  `judgement, score` (4.13) and the statement table's `value` index. Without them, the
  resolver refresh after every decision scanned the whole table, and on a full corpus
  with a busy disk an `xref --threshold` run passed nomenklatura's 10 s statement
  timeout. The first run after upgrading builds them (41 s on a 2.3 GB statement table).
- `xref` removes open suggestions whose source or target is no longer in the store before
  it writes new ones, and logs how many. They pointed at entities that had gone, such as
  composites replaced by NER splits, inflated the review queue, and would have become
  judgements about nothing under an auto-merge threshold. Judgements are never removed
  ([xref keeps suggestions for entities that no longer exist](https://github.com/openlobbying/muckrake/issues/55)).
- Applying an approved NER split no longer merges relationships from different
  splits. A fragment without a name, such as an `Employment`, was given an ID
  hashed from its properties before its `$ref:` values were resolved, so every
  split's "`$ref:p1` employed by `$ref:o1`" with the same role shared one ID.
  The ID is now hashed after the refs are resolved. Nameless fragments get new
  IDs at the next `load`
  ([NER: relationship fragments from different splits share an ID, merging unrelated relationships](https://github.com/openlobbying/muckrake/issues/73)).

## [0.5.1] - 2026-11-25

A patch release: a release over 2 GiB can be built.

### Fixed

- `release-build` no longer fails on a release pack over 2 GiB: `size_bytes` in
  `dataset_run_artifacts` and `release_artifacts` is now `BIGINT`. On Postgres,
  `init_database` widens the column in existing tables (SQLite's integers are
  already 64-bit).

## [0.5.0] - 2026-11-25

`crawl` needs far less memory for large datasets. A minor version:
`load_timestamps` returns a `FirstSeen` instead of a `dict`.

### Changed

- `crawl` holds the previous run's `first_seen` timestamps in far less memory:
  `muckrake.timestamps.FirstSeen` keeps each SHA-1 statement ID as a 20-byte
  digest in a sorted numpy array and each timestamp as an index into the
  distinct ones, ~24 bytes a statement instead of ~190 in a `dict`. Loading a
  10.7M-statement pack now peaks at 731 MB and holds 250 MB, down from 2.2 GB
  and 2.05 GB; the output is unchanged. `load_timestamps` returns a `FirstSeen`,
  and `Dataset(timestamps=...)` takes one (a mapping still works). numpy is now
  a direct dependency (it already came with pandas).

## [0.4.0] - 2026-11-25

muckrake now runs on the current nomenklatura and followthemoney, and the
published database is faster to read. A minor version: `get_resolver()` is
gone and the minimum dependency versions went up.

### Added

- `release-publish` gives the published database a partial index on
  `statement(value)` for identifiers (`ix_statement_value_identifier`, SQLite
  and Postgres), which serves lookups by registration or tax number
  (`prop_type = 'identifier' AND value = ...`). They used to scan every
  statement.

### Changed

- Ported to nomenklatura 4.18 and followthemoney 4.11, now the minimum versions
  (`nomenklatura>=4.18`, `followthemoney>=4.11`), so consumers no longer need to
  pin `nomenklatura<4.6`. nomenklatura's `Resolver` and `Cache` now run on a
  `nomenklatura.db.Session` and `SQLStore` takes an engine; muckrake follows.
- `muckrake.db.get_resolver()` is replaced by `open_resolver()`, a context
  manager that yields a loaded resolver and commits its writes when the block
  exits (rolling back if it raises), and `get_linker()` for read-only access to
  the merges.
- `xref` commits its suggestions in batches as it runs (nomenklatura's own
  checkpoints), so an interrupted run keeps what it suggested so far. It used to
  run in one transaction.
- Suggestions that a judgement supersedes are now soft-deleted and stay in the
  `resolver` table until `xref-prune`; nomenklatura used to hard-delete them on
  every commit.
- The statement table gets nomenklatura's partial index on `value` for
  entity-typed statements (`ix_statement_value_entity`), which serves "what
  points at this entity?" queries. It is created in new databases, in each
  Postgres release publish, and in an existing database the first time a SQL
  store opens it (a one-off index build on a large database).
- Postgres search (`search_entities`, the `search` command, applications' search
  endpoints) is about ten times faster on large releases: its fuzzy-match
  conditions use pg_trgm's `%` and `<%` operators, which the `entity_search`
  trigram indexes serve, instead of comparing `similarity()` to a threshold,
  which scanned every row. Results are the same, except that a similarity
  exactly equal to a threshold (0.25, or 0.55 for word similarity) now matches.

### Fixed

- `muckrake add` still rejects an entity missing a required property:
  followthemoney 4.11's `Schema.validate` only checks the properties it is
  given, so muckrake now passes the required ones too.

## [0.3.1] - 2026-10-15

Follow-up to 0.3.0 from the documentation audit: dependency and loading fixes,
the last consumer-specific values removed from the dedupe code, and checks that
keep the docs accurate.

### Changed

- `org-id>=0.1.1` is now required, so installs always get the version without
  the ID-generation hot loop (0.3.0 allowed 0.1.0).
- The `dedupe` TUI no longer links entities to a hard-coded website. Set
  `MUCKRAKE_PROFILE_URL` (e.g. `https://example.org/entity/%s`) to show links.
- Judgements recorded through the web-review backend
  (`record_dedupe_judgement`, `record_dedupe_cluster_judgement`) no longer get a
  built-in application prefix on the resolver user. Callers that want one pass
  `user_prefix=`.

### Fixed

- OpenRouter models failed to load with the locked `openai` 2.21.0, which is older than
  the locked `pydantic-ai-slim` needs; `openai` is now locked at 3.31.0, and a test loads
  each LLM provider. ([OpenRouter models fail to load with the locked openai 2.21.0](https://github.com/openlobbying/muckrake/issues/56))
- Every command creates the directory of a SQLite database before opening it,
  so a fresh checkout without `data/` no longer fails with "unable to open
  database file".
- Enabling Logfire for LLM extraction no longer loads a second `.env` from the
  muckrake package's parent directory, which ignored `MUCKRAKE_ENV_FILE` and
  `ENVIRONMENT=production`.

### Documentation

- Correction to 0.3.0: LevelDB (`plyvel`) is needed by `xref`, `dedupe`,
  `dedupe-edges` and `export`, not only `xref`; every other command runs without it.
- `release-publish` requires `MUCKRAKE_PUBLISHED_DATABASE_URL` to name a separate
  database; the docs had called it optional.
- Correction to 0.3.0: a failed `release-publish` leaves the previous statements
  in place, but not the previous resolver, which is copied first in its own
  transaction.
- A README quickstart with a bundled example dataset (`examples/hello_dataset/`),
  a self-contained contributing guide, and generated references for the CLI
  (`docs/cli.md`) and environment variables (`docs/env.md`).

### Development

- CI checks that the generated references are current, that muckrake mentions no
  consuming project (`scripts/litmus.sh`), and that Markdown links resolve. The
  `Publish` workflow installs ICU like CI does.
- Moved the unmaintained crawler stubs in `datasets_to_do/` to the openlobbying repo (`datasets_parked/`).

## [0.3.0] - 2026-10-15

Hardening for full-scale ingests: crawls survive bad sources, loads and publishes
are atomic, publishing to Postgres is about 13 times faster, and LLM entity
extraction runs at full scale with its paid results kept.

### Added

- Crawl units of work: `Dataset.run_unit` runs one source (a file, a page, a
  sheet) and records a failure instead of aborting the crawl. A run with failed
  units ends with the new `partial` status, and `muckrake crawl --retry-failed`
  re-runs only the failed units.
  ([Crawl units of work: skip-and-report failures, partial runs, --retry-failed](https://github.com/openlobbying/muckrake/pull/35))
- Completeness warnings: `Dataset.warn_incomplete` records that a crawl knowingly
  skipped data and marks the run `partial`; `release-build` reports the warnings
  of every run it includes.
  ([Completeness warnings: Dataset.warn_incomplete marks runs partial](https://github.com/openlobbying/muckrake/pull/37))
- Entity extraction at full scale ([NER at full scale: concurrent extraction, auto review, export/import, Anthropic](https://github.com/openlobbying/muckrake/pull/47)):
  - `ner-extract --workers N` extracts N texts concurrently, and each distinct
    text is extracted once across all datasets (approved candidates already
    applied by text everywhere).
  - `ner-review --auto` approves every pending split and rejects extractions
    that only repeat the source text, recorded as reviewer `muckrake/auto`.
    Decisions made in the review TUI are never overwritten.
  - `ner-export` / `ner-import` save and restore candidates and review
    decisions as JSON lines, so paid extractions survive a lost database and
    are never repeated. Import never overwrites a local decision.
  - The LLM extractor can use Anthropic models (`LLM_MODEL=anthropic:<model>`
    with `ANTHROPIC_API_KEY`) as well as OpenRouter.
- A shared HTTP session for `fetch_*` with retries, backoff and rate limiting.
  ([Resilient fetch layer: shared polite session with retry, backoff and rate limiting](https://github.com/openlobbying/muckrake/pull/22))
- A Dockerfile and a standalone compose file (Postgres on port 5433, CLI runner
  behind the `tools` profile).
  ([Containerise: Dockerfile + standalone compose](https://github.com/openlobbying/muckrake/pull/20))

### Changed

- `release-publish` on Postgres copies the release pack into a new statement
  table and search view and swaps them in, instead of upserting row by row.
  A full release (5.2M statements) publishes in 8 minutes instead of 107.
  Readers keep seeing the previous release until the swap commits. SQLite keeps
  the row-by-row writer.
  ([Publish to Postgres with COPY and a table swap](https://github.com/openlobbying/muckrake/pull/44))
- `load` and `release-publish` each run in one transaction, so a failure rolls
  back and leaves the previous data intact.
  ([Atomic load and publish: one transaction, rolled back on failure](https://github.com/openlobbying/muckrake/pull/38))
- The LevelDB store is imported lazily, so only `xref` needs `plyvel`; the rest
  of the CLI runs without it (for example natively on macOS).
  ([Import the LevelDB store lazily so only xref needs plyvel](https://github.com/openlobbying/muckrake/pull/36))
- `pydantic-ai-slim` is held below 2, and vulnerable locked dependencies are
  upgraded. ([Upgrade vulnerable locked dependencies; hold pydantic-ai below 2](https://github.com/openlobbying/muckrake/pull/42))
- `ner-extract` only sends texts containing `,`, `;` or `:`. "and", "&" and
  brackets alone are nearly always one name, and sending them wasted about a
  quarter of LLM calls. ([NER at full scale: concurrent extraction, auto review, export/import, Anthropic](https://github.com/openlobbying/muckrake/pull/47))
- `org-id` 0.1.1 removes an ID-generation hot loop that dominated crawl time.

### Fixed

- The search-view rebuild no longer hits nomenklatura's statement timeout at
  full scale. ([Lift nomenklatura's statement timeout for the search-view rebuild](https://github.com/openlobbying/muckrake/pull/40))
- `parse_day_range` handles ranges across months where the start year is
  omitted, and `_` as a separator.
  ([parse_day_range: cross-month ranges with omitted start year and underscore separator](https://github.com/openlobbying/muckrake/pull/23))

### Development

- ruff, mypy and pre-commit, with all findings fixed
  ([Adopt tooling baseline: ruff, mypy, pre-commit](https://github.com/openlobbying/muckrake/pull/24)).
- Test coverage across core
  ([Introduce test coverage across muckrake core](https://github.com/openlobbying/muckrake/pull/25),
  [Tests: strict xfail for desired load/release behaviour; fix stale org-id pin](https://github.com/openlobbying/muckrake/pull/33)).
- CI on pull requests
  ([Add CI on PRs; relock dev dependencies](https://github.com/openlobbying/muckrake/pull/34)),
  with a Postgres service for the Postgres-only tests
  ([Publish to Postgres with COPY and a table swap](https://github.com/openlobbying/muckrake/pull/44)).
- A contributing guide
  ([Add CONTRIBUTING.md](https://github.com/openlobbying/muckrake/pull/31)).

## Earlier versions

See the [GitHub releases](https://github.com/openlobbying/muckrake/releases) for
0.2.1 and before.

[Unreleased]: https://github.com/openlobbying/muckrake/compare/v0.7.0...develop
[0.7.0]: https://github.com/openlobbying/muckrake/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/openlobbying/muckrake/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/openlobbying/muckrake/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/openlobbying/muckrake/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/openlobbying/muckrake/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/openlobbying/muckrake/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/openlobbying/muckrake/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/openlobbying/muckrake/compare/v0.2.1...v0.3.0
