# Stable entity IDs

An entity's ID is how everything else finds it: links to its page, the
resolver's judgements, and `first_seen`, which a statement keeps only while its
ID stays the same. A crawler should give an entity the same ID on every run,
for as long as the source describes the same thing. Adapted from zavod's
[entity ID guide](https://github.com/opensanctions/opensanctions/blob/9d55eace7e21cc3d2b7052fa16e25f339cc5f8ad/zavod/docs/best_practices/entity_id.md).

## Make IDs from the source

- Prefer the source's own identifier: a register number, a record ID. With an
  identifier from a known register, `dataset.make_id(reg_nr=..., register=...)`
  gives an [org-id](https://org-id.guide/) (`GB-COH-01234567`) that every dataset
  with that number shares.
- Otherwise hash what identifies the record in the source:
  `dataset.make_id("director", company_id, name)`, scoped to what makes it
  unique (here, the company), so the same name elsewhere is another entity.
  Never identify a person by their name alone.
- Hash the source's raw values. Cleaning them first (trimming, changing case,
  normalising names) ties the ID to that code: change it, and every ID moves.
- Keep the IDs of entities that can be matched (people, companies,
  organisations) the most stable. A relationship's ID can follow its ends.

## When an ID has to change

A better identifier turns up, or the old recipe was wrong. Then join each old ID
to its new one in the crawl that ships the change:

```python
entity.id = dataset.make_id(reg_nr=number, register="GB-COH")
dataset.rekey(dataset.make_id("company", name), entity.id)
```

`dataset.rekey(old_id, new_id)` records a positive judgement by
`muckrake/rekey` in the working database's resolver, so the published data,
links and judgements on the old ID reach the new one. Run the crawl once, then
remove the call: the judgement stays. It does nothing when the two IDs are
already one cluster, and fails when a judgement keeps them apart.

Rekey judgements count as a person's in `resolver-export`, since nothing
recreates them once the call is gone: back them up with the others.
