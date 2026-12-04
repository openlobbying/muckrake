# Strict crawling

A crawler that meets data it doesn't understand should say so, by crashing or by
recording a warning, rather than quietly carry on. Sources change without notice:
a column is added or renamed, a category gains a new value, a page is rewritten.
A crawler that absorbs such a change without noticing can drop facts, attach
them to the wrong entity, or misstate what the source says, and nobody finds out
until a reader does. Maintenance work is cheaper than a wrong claim, so a strict
crawler prefers to make work for its maintainers.

The goal: every source value the crawler is meant to cover is either mapped,
deliberately ignored, or reported. This page describes the tools muckrake gives
you for that. It's adapted from zavod's
[strict interpretation](https://github.com/opensanctions/opensanctions/blob/9d55eace7e21cc3d2b7052fa16e25f339cc5f8ad/zavod/docs/best_practices/strict_interpretation.md)
and
[change detection](https://github.com/opensanctions/opensanctions/blob/9d55eace7e21cc3d2b7052fa16e25f339cc5f8ad/zavod/docs/best_practices/change_detection.md)
guides.

## Decide what's in scope

How much of a source a crawler must account for depends on the source.

- **Compact, structured registers** (sanctions lists, company registers, donation
  records): the whole record is in scope by default. Any field may matter, so a
  new one deserves a warning.
- **Content-rich sources** (a parliament's website, a news page): the source
  publishes much more than the crawler sets out to capture. Choose the scope
  deliberately, and be strict inside it. Content outside it can change freely.
- **Categorical fields that decide how a record is read** (the type of an entity,
  the kind of a relationship, a role) are always in scope, whatever the source.

## Pick how loud to be

- **Crash** when carrying on would emit wrong or ambiguous data, or when a broken
  assumption invalidates the whole parse (a renamed column, a missing table).
  Inside `dataset.run_unit(...)`, an exception fails only that unit: nothing
  from it is emitted, the run finishes `partial`, and `crawl --retry-failed`
  runs it again once the crawler is fixed.
- **Warn** with `dataset.warn_incomplete(reason, **context)` when one value or
  record can't be mapped but the rest of the output is still right. The run
  finishes `partial` and the warning is counted by reason, so it can't be missed.
  Treat a warning as an alarm to resolve, not a state to live with.

Never only log: a log line nobody reads is a silent gap.

Entities from `dataset.make` warn about values their property type rejects (a
date like `31.02.2020`) or that are too long. When you've looked at such a value
and know what it means, fix it once in `config.yml` with a `type.<type name>`
lookup rather than in crawler code: the value is mapped before cleaning, and the
statement keeps the source's text as `original_value`, with `origin: lookup`.

```yaml
lookups:
  type.date:
    options:
      - match: "31.02.2020"
        value: "2020-02-29"
      - match: "necunoscut"   # "unknown": no date, by decision
        value: null
  type.country:
    options:
      - match: "Moldova and Romania"
        values: [md, ro]
```

A value mapped to nothing is dropped without a warning: the config records the
decision.

## Structured records: pop, then audit

For records that arrive as dicts (JSON objects, CSV or spreadsheet rows, XML
elements you've turned into dicts), remove each field with `pop()` as you map it,
and finish the record with `dataset.audit_data(record, ignore=[...])`:

```python
def crawl_row(dataset, row):
    company = dataset.make("Company")
    company.id = dataset.make_id(row.pop("number"))
    company.add("name", row.pop("name"))
    company.add("incorporationDate", row.pop("incorporated", None))
    dataset.audit_data(row, ignore=["last_updated"], number=company.id)
    dataset.emit(company)
```

- `row.pop("name")`, without a default, raises `KeyError` the day the source
  drops or renames the field. Give a default only to fields that are genuinely
  optional.
- `audit_data` records an "unmapped source field" warning, naming the field, for
  every non-empty field left in the record. Empty leftovers (`None`, blank
  strings, empty lists) are skipped. Extra keyword arguments go into each
  warning's context, to find the record again.
- `ignore` lists the fields you've decided are out of scope. It's also the
  written record of that decision, next to the code it governs. A field the
  source adds later isn't in it, and produces a warning.
- Nested dicts are walked, and their fields named by dotted paths
  (`address.city`), so you can pop from a nested record in place and audit the
  whole record once. Ignoring `meta` skips everything under it.

Don't "handle" an unmapped field by pasting it into a `notes` or `description`
property. Out of scope means left alone.

## Free-form HTML: strict selectors

A web page has no record to exhaust. Strictness lives in how you select:

- check that a selection found what it should (`assert len(rows) > 0`, or the
  exact count when it's known) before looping over it, so a changed page fails
  instead of producing nothing;
- select one element where you expect one, and fail on zero or several;
- assert the invariants of a valid parse (`assert name, url`) at the line that
  depends on them.

## Categorical fields: no fallbacks

When a field decides how a record is read, list every value you know, for
example in a datapatch lookup in `config.yml` read with `dataset.lookup(name,
value)`, and treat anything else as an error. Never fall through to a default
schema or role: a bare `else` that maps unknown categories to `LegalEntity` is
exactly the silent misreading strictness exists to prevent.

## Detect source changes

Some crawlers depend on content that code can't fully check: a mapping
extracted by hand from a PDF, a page whose prose decided the crawler's
configuration, a document replaced at the same URL. For those, record a hash of
the version you reviewed and compare it on every crawl with
`dataset.assert_hash(source, expected)`:

```python
page = dataset.fetch_html(URL)
(programme,) = page.xpath("//div[@id='programme']")
dataset.assert_hash(programme, "3f1c…", text_only=True, url=URL)
```

- `source` is text, bytes, a file `Path` (from `fetch_resource`, say) or an lxml
  element. An element is hashed by its canonical markup, or with
  `text_only=True` by its text alone, so restyling doesn't count.
- On a mismatch it records a "source changed" warning with the expected and
  actual hashes and returns `False`. With `raise_exc=True` it raises
  `SourceChanged` instead, for when carrying on would emit wrong data.
- `muckrake.strict.content_hash(source, text_only=...)` computes the hash, to
  record the expected value of a source you've just reviewed.

Watch the smallest part of the source whose change needs action. A whole page
changes with every new footer, timestamp or advert, and a detector that always
fires teaches maintainers to ignore it.

A matching hash proves the source is the version someone reviewed. It doesn't
prove the crawler reads it correctly. Where a structural check can express the
same expectation (a required field, a selection count, a lookup), prefer it: it
fails closer to the cause.

### When the hash changes

Look at what changed in the source before touching the expected hash.

- **The data changed**: update the crawler or its hand-maintained data, and the
  expected hash with it, in the same change.
- **Only presentation changed**: check the output is still right, then accept
  the new hash and say in the change why it doesn't affect the data. If it
  keeps happening, watch a smaller node, or use `text_only=True`.
- **You can't tell yet**: leave the old hash, and the warning, in place.

Never accept a new hash just because the warning shows it.
