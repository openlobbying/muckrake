import getpass
import json
import logging
import sys
from pathlib import Path

import click
from nomenklatura.matching import DefaultAlgorithm

from muckrake.crawl import close_dead_runs, run_crawl
from muckrake.dataset import clear_dataset, find_datasets, list_datasets, load_config
from muckrake.db import open_resolver
from muckrake.dedupe import (
    run_dedupe,
    run_dedupe_edges,
    run_dedupe_explode,
    run_merge,
    run_prune,
    run_xref,
)
from muckrake.dedupe.backup import export_judgements, import_judgements
from muckrake.entity_query import (
    get_entity_payload,
    normalize_schema_filter,
    search_entity_payload,
)
from muckrake.entity_write import add_entity as run_add_entity
from muckrake.entity_write import build_entity_spec
from muckrake.entity_write import update_entity as run_update_entity
from muckrake.extract.ner import run_ner_auto_review, run_ner_extract, run_ner_review
from muckrake.extract.ner.engines import list_extractors
from muckrake.extract.ner.storage import AUTO_REVIEWER, export_candidates, import_candidates
from muckrake.extract.ner.storage import get_connection as get_ner_connection
from muckrake.load import run_load
from muckrake.logging import configure_logging
from muckrake.prune import apply_prune, plan_prune
from muckrake.release import list_releases, run_release_build, run_release_publish
from muckrake.settings import ensure_sqlite_dirs, get_published_sql_uri, get_working_sql_uri

log = logging.getLogger("muckrake")


def _logging_level(verbose: int) -> int:
    if verbose <= 0:
        return logging.WARNING
    if verbose == 1:
        return logging.INFO
    return logging.DEBUG


class MuckrakeGroup(click.Group):
    COMMAND_GROUPS = [
        ("List all available datasets", ["list"]),
        ("Crawl and extract", ["crawl"]),
        ("Named-entity recognition", ["ner-extract", "ner-review", "ner-export", "ner-import"]),
        (
            "Deduplicate",
            [
                "xref",
                "xref-prune",
                "dedupe",
                "dedupe-manual",
                "dedupe-explode",
                "dedupe-edges",
                "resolver-export",
                "resolver-import",
            ],
        ),
        ("Build releases", ["release-build", "release-list", "release-publish"]),
        ("Manage storage", ["artifact-prune"]),
        ("Load to database", ["load", "export"]),
        ("Inspect and edit entities", ["add", "get", "search", "update"]),
    ]

    def list_commands(self, ctx):
        ordered = []
        seen = set()
        for _, commands in self.COMMAND_GROUPS:
            for command in commands:
                if command in self.commands and command not in seen:
                    ordered.append(command)
                    seen.add(command)

        for command in sorted(self.commands):
            if command not in seen:
                ordered.append(command)

        return ordered

    def format_commands(self, ctx, formatter):
        seen = set()
        for heading, commands in self.COMMAND_GROUPS:
            rows = []
            for command in commands:
                cmd = self.get_command(ctx, command)
                if cmd is None or cmd.hidden:
                    continue
                rows.append((command, cmd.get_short_help_str(formatter.width)))
                seen.add(command)

            if rows:
                with formatter.section(heading):
                    formatter.write_dl(rows)

        other_rows = []
        for command in sorted(self.commands):
            if command in seen:
                continue
            cmd = self.get_command(ctx, command)
            if cmd is None or cmd.hidden:
                continue
            other_rows.append((command, cmd.get_short_help_str(formatter.width)))

        if other_rows:
            with formatter.section("Other commands"):
                formatter.write_dl(other_rows)


@click.group(cls=MuckrakeGroup)
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Increase logging verbosity. Repeat for debug output.",
)
def cli(verbose):
    """Muckrake: A minimal FtM data processing framework."""
    configure_logging(level=_logging_level(verbose))
    ensure_sqlite_dirs(get_working_sql_uri(), get_published_sql_uri())


@cli.command()
@click.argument("dataset_name", required=False)
@click.option("--output", "-o", type=click.Path(), help="Override output path")
@click.option(
    "--clear",
    "-c",
    is_flag=True,
    default=False,
    help="Clear dataset data before crawling",
)
@click.option(
    "--retry-failed",
    is_flag=True,
    default=False,
    help=(
        "Carry over the units that succeeded in the dataset's latest crawl and re-run "
        "the rest (failed units, and any never reached if that crawl crashed)"
    ),
)
def crawl(dataset_name, output, clear, retry_failed):
    """Crawl one or all datasets.

    DATASET_NAME should be the dataset name from config.yml (e.g., hello).
    If not provided, crawls all datasets.
    """
    if retry_failed and not dataset_name:
        raise click.UsageError("--retry-failed needs a DATASET_NAME")
    configs = find_datasets(dataset_name)

    if dataset_name and not configs:
        click.echo(f"Error: Dataset '{dataset_name}' not found", err=True)
        click.echo("\nAvailable datasets:", err=True)
        for ds in list_datasets():
            click.echo(f"  - {ds.name}", err=True)
        sys.exit(1)

    for config in configs:
        if clear:
            clear_dataset(load_config(config).name)
        run_crawl(config, output, retry_failed=retry_failed)


@cli.command("list")
def list_cmd():
    """List all available datasets."""
    datasets = list_datasets()
    if not datasets:
        click.echo("No datasets found")
        return

    click.echo("Available datasets:")
    for ds in datasets:
        title = ds.to_dict().get("title", "")
        click.echo(f"  {ds.name:<30} {title}")


def _emit_json(payload, pretty: bool) -> None:
    if pretty:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        click.echo(json.dumps(payload, sort_keys=True))


def _working_uri() -> str:
    return get_working_sql_uri()


@cli.command("add")
@click.option("--schema", "schema_name", required=True, help="FtM schema name")
@click.option("--dataset", required=True, help="Dataset name used for provenance")
@click.option("--source", "source_ref", required=True, help="Durable source reference")
@click.option("--id", "entity_id", help="Explicit FtM entity ID")
@click.option(
    "--id-part",
    "id_parts",
    multiple=True,
    help="Stable key component used to generate an ID. Repeat as needed.",
)
@click.option("--key-prefix", help="Optional FtM key prefix for generated IDs")
@click.option(
    "--property",
    "property_items",
    multiple=True,
    required=True,
    help="Entity property in KEY=VALUE form. Repeat for more values.",
)
@click.option("--pretty", is_flag=True, default=False, help="Pretty-print JSON output")
def add_cmd(
    schema_name,
    dataset,
    source_ref,
    entity_id,
    id_parts,
    key_prefix,
    property_items,
    pretty,
):
    """Add or update one FtM entity in the working database."""
    try:
        spec = build_entity_spec(
            schema_name=schema_name,
            dataset=dataset,
            source_ref=source_ref,
            entity_id=entity_id,
            id_parts=list(id_parts),
            key_prefix=key_prefix,
            property_items=list(property_items),
        )
        _emit_json(run_add_entity(spec, uri=_working_uri()), pretty)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("get")
@click.argument("entity_id", required=True)
@click.option("--pretty", is_flag=True, default=False, help="Pretty-print JSON output")
def get_cmd(entity_id, pretty):
    """Get one FtM entity by canonical ID from the working database."""
    try:
        payload = get_entity_payload(entity_id, uri=_working_uri())
        if payload is None:
            raise ValueError(f"Entity not found: {entity_id}")
        _emit_json({"status": "ok", "entity": payload}, pretty)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("search")
@click.argument("query", required=False, default="")
@click.option("--schema", "schemas", multiple=True, help="Filter by FtM schema")
@click.option("--limit", type=int, default=20, help="Maximum number of results")
@click.option("--offset", type=int, default=0, help="Result offset")
@click.option("--pretty", is_flag=True, default=False, help="Pretty-print JSON output")
def search_cmd(query, schemas, limit, offset, pretty):
    """Search FtM entities in the working database."""
    try:
        limit = max(1, min(limit, 100))
        offset = max(0, offset)
        requested_schema = list(schemas) if schemas else []
        applied_schema = normalize_schema_filter(requested_schema)
        response = search_entity_payload(
            query.strip(), requested_schema, limit, offset, uri=_working_uri()
        )
        _emit_json(
            {
                "status": "ok",
                "query": query,
                "results": response.results,
                "total": response.total,
                "offset": response.offset,
                "limit": response.limit,
                "has_next": response.has_next,
                "requested_schema": requested_schema,
                "applied_schema": applied_schema,
            },
            pretty,
        )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("update")
@click.argument("entity_id", required=True)
@click.option("--schema", "schema_name", help="Optional replacement FtM schema name")
@click.option("--dataset", help="Replacement dataset name used for rewritten provenance")
@click.option(
    "--source", "source_ref", help="Replacement source reference for rewritten provenance"
)
@click.option(
    "--property",
    "property_items",
    multiple=True,
    required=True,
    help="Entity property in KEY=VALUE form. Repeat for more values.",
)
@click.option("--pretty", is_flag=True, default=False, help="Pretty-print JSON output")
def update_cmd(entity_id, schema_name, dataset, source_ref, property_items, pretty):
    """Update one FtM entity in the working database by ID."""
    try:
        _emit_json(
            run_update_entity(
                entity_id,
                property_items=list(property_items),
                dataset=dataset,
                source_ref=source_ref,
                schema_name=schema_name,
                uri=_working_uri(),
            ),
            pretty,
        )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command()
@click.option("--output", "-o", type=click.Path(), required=True, help="Output file path")
@click.option("--dataset", "-d", help="Filter by dataset")
def export(output, dataset):
    """Export entities to FtM JSON."""
    try:
        from muckrake.export import run_export_ftm

        run_export_ftm(Path(output), dataset)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command()
@click.argument("dataset_name", nargs=-1, required=False)
@click.option("--limit", "-l", type=int, default=50000, help="Candidate limit")
@click.option("--threshold", "-t", type=float, help="Auto-merge threshold")
@click.option("--algorithm", "-a", default=DefaultAlgorithm.NAME, help="Algorithm")
@click.option("--schema", "-s", help="Filter by schema")
@click.option("--focus-dataset", "-f", "focus_dataset", help="Focus on a dataset")
@click.option(
    "--memory",
    type=click.IntRange(min=1),
    help="Memory limit of the DuckDB blocking index, in MB [default: NOMENKLATURA_DUCKDB_MEMORY]",
)
@click.option(
    "--unique-identifier",
    "unique_identifiers",
    multiple=True,
    metavar="PROP[=PATTERN]",
    help="A property whose values identify one entity (registrationNumber, say), "
    "optionally only the values matching PATTERN (one register's numbers). Pairs with "
    "values on both sides and none in common aren't suggested. Repeat for several.",
)
@click.option(
    "--merge-identical",
    is_flag=True,
    default=False,
    help="Merge pairs that share a --unique-identifier value, as muckrake/xref-logic, "
    "instead of suggesting them for review.",
)
@click.option(
    "--discount-internal",
    type=click.FloatRange(0, 1),
    default=0.7,
    show_default=True,
    help="Factor applied to the score of pairs whose entities share a dataset.",
)
def xref(
    dataset_name,
    limit,
    threshold,
    algorithm,
    schema,
    focus_dataset,
    memory,
    unique_identifiers,
    merge_identical,
    discount_internal,
):
    """Generate deduplication candidates.

    Loads the named datasets, or every dataset when none is named, and removes
    xref's earlier suggestions about entities no longer among them. Suggestions
    are only removed when every dataset loaded has a statements pack.
    """
    try:
        run_xref(
            dataset_name or None,
            limit=limit,
            threshold=threshold,
            algorithm=algorithm,
            schema=schema,
            focus_dataset=focus_dataset,
            memory=memory,
            unique_identifiers=unique_identifiers,
            merge_identical=merge_identical,
            discount_internal=discount_internal,
        )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command()
def dedupe():
    """Interactively judge candidates."""
    try:
        run_dedupe()
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("dedupe-manual")
@click.argument("entity_ids", nargs=-1, required=True)
@click.option("--force", "-f", is_flag=True, default=False, help="Force merge")
def dedupe_manual(entity_ids, force):
    """Manually merge entities as duplicates."""
    try:
        run_merge(entity_ids, force=force)
    except ValueError as ve:
        click.echo(f"Error: {ve}", err=True)
        sys.exit(1)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("dedupe-explode")
@click.argument("entity_id", required=True)
def dedupe_explode(entity_id):
    """Undo deduplication by exploding a merged cluster."""
    try:
        run_dedupe_explode(entity_id)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("xref-prune")
def xref_prune():
    """Remove dedupe candidates from the resolver."""
    try:
        run_prune()
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("resolver-export")
@click.argument("path", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "--all",
    "include_automatic",
    is_flag=True,
    default=False,
    help="Also export judgements made automatically (by xref and dedupe-edges)",
)
def resolver_export(path, include_automatic):
    """Save the resolver's judgements to a JSON lines file (.gz to compress).

    By default only judgements made by a person are saved; automatic ones can be
    regenerated. Suggestions are never saved.
    """
    with open_resolver() as resolver:
        count = export_judgements(resolver, path, include_automatic=include_automatic)
    click.echo(f"Exported {count} judgements to {path}")


@cli.command("resolver-import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def resolver_import(path):
    """Add judgements from an export; pairs already judged here are kept as they are."""
    with open_resolver() as resolver:
        result = import_judgements(resolver, path)
    click.echo(
        f"Imported {result.imported} judgements; kept {result.kept} already judged here; "
        f"blocked {result.blocked}: merges that would join entities kept apart, or "
        "judgements against a cluster that isn't here (each logged above)."
    )


@cli.command("dedupe-edges")
@click.argument("dataset_name", required=False)
@click.option(
    "--max-gap-days",
    type=int,
    default=1,
    show_default=True,
    help="Maximum allowed gap days between adjacent edges",
)
@click.option("--dry-run", is_flag=True, default=False, help="Show changes only")
@click.option(
    "--schema",
    "schemata",
    multiple=True,
    default=["Representation"],
    show_default=True,
    metavar="SCHEMA",
    help="Relationship schema to deduplicate (an edge with a period, such as Employment "
    "or Membership). Repeat for several.",
)
def dedupe_edges(dataset_name, max_gap_days, dry_run, schemata):
    """Merge relationship edges that are one relationship, across datasets.

    Two edges of a schema merge when they have the same ends and role and their
    periods touch or overlap (within --max-gap-days).
    """
    try:
        run_dedupe_edges(
            dataset_name=dataset_name,
            max_gap_days=max_gap_days,
            dry_run=dry_run,
            schemata=schemata,
        )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command()
@click.argument("dataset_name", required=False)
@click.option("--run-id", type=int, help="Load statements from a specific dataset run")
def load(dataset_name, run_id):
    """Load statements into the database.

    DATASET_NAME should be the dataset name from config.yml (e.g., hello).
    If not provided, loads all datasets.
    """
    try:
        run_load(dataset_name, run_id=run_id)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("ner-extract")
@click.argument("dataset_name", required=False)
@click.option("--limit", "limit", type=int, default=None, help="Max candidate rows")
@click.option("--entity-id", "entity_id", help="Extract only for one entity ID")
@click.option(
    "--extractor",
    "extractor_name",
    type=click.Choice(list_extractors()),
    default="llm",
    show_default=True,
    help="Extraction strategy",
)
@click.option(
    "--workers", type=int, default=1, show_default=True, help="Texts extracted concurrently"
)
def ner_extract(dataset_name, limit, entity_id, extractor_name, workers):
    """Extract named entities from statement text fields."""
    try:
        run_ner_extract(
            dataset_name=dataset_name,
            limit=limit,
            entity_id=entity_id,
            extractor_name=extractor_name,
            workers=workers,
        )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("ner-review")
@click.argument("dataset_name", required=False)
@click.option("--limit", "limit", type=int, default=None, help="Max pending candidates")
@click.option(
    "--auto",
    is_flag=True,
    default=False,
    help="Approve every pending split without review; reject unsplit extractions",
)
@click.option(
    "--sample",
    "sample",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Review a sample of N random auto-approved candidates: draw only enough to bring "
        "the sample up to N, then review those not yet decided by a person (rerun to resume)"
    ),
)
@click.option(
    "--rejected",
    is_flag=True,
    default=False,
    help="With --sample, sample auto-rejected candidates instead of auto-approved ones",
)
@click.option(
    "--reviewer",
    envvar="MUCKRAKE_REVIEWER",
    default=None,
    help=(
        "Name recorded as the reviewer of each decision (default: MUCKRAKE_REVIEWER, then "
        "your login name). Name a model reviewer model:<name>"
    ),
)
def ner_review(dataset_name, limit, auto, sample, rejected, reviewer):
    """Review pending NER extraction candidates."""
    if rejected and sample is None:
        raise click.UsageError("--rejected needs --sample.")
    if sample is not None and auto:
        raise click.UsageError("--sample can't be combined with --auto.")
    if sample is not None and limit is not None:
        raise click.UsageError("--sample can't be combined with --limit.")
    reviewer = reviewer or getpass.getuser()
    if not auto and reviewer in {"root", AUTO_REVIEWER}:
        raise click.UsageError(
            f"Reviewer '{reviewer}' doesn't say who is reviewing: name yourself with "
            "--reviewer or MUCKRAKE_REVIEWER."
        )
    try:
        if auto:
            run_ner_auto_review(dataset_name=dataset_name)
        else:
            run_ner_review(
                reviewer=reviewer,
                dataset_name=dataset_name,
                limit=limit,
                sample=sample,
                pool="rejected" if rejected else "approved",
            )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("ner-export")
@click.argument("path", type=click.Path(dir_okay=False, path_type=Path))
def ner_export(path):
    """Save all NER candidates and review decisions to a JSON lines file (.gz to compress)."""
    conn = get_ner_connection()
    try:
        click.echo(f"Exported {export_candidates(conn, path)} candidates to {path}")
    finally:
        conn.close()


@cli.command("ner-import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def ner_import(path):
    """Add NER candidates from an export; candidates already present are kept as they are."""
    conn = get_ner_connection()
    try:
        imported, present = import_candidates(conn, path)
        click.echo(f"Imported {imported} candidates; {present} were already present.")
    finally:
        conn.close()


@cli.command("release-build")
@click.argument("dataset_name", nargs=-1, required=False)
@click.option("--notes", help="Optional release notes")
@click.option(
    "--allow-failed-assertions",
    "allow_failed_assertions",
    multiple=True,
    metavar="DATASET",
    help="Build even if DATASET fails a `min` assertion; the manifest records the "
    "override. Repeat for several datasets.",
)
@click.option(
    "--allow-incomplete",
    "allow_incomplete",
    multiple=True,
    metavar="DATASET",
    help="Build even if DATASET's partial run is below its min_unit_success; the "
    "manifest records the override. Repeat for several datasets.",
)
@click.option(
    "--exclude",
    multiple=True,
    metavar="DATASET",
    help="Leave DATASET out of the release (one with no successful run, say); the "
    "manifest records it. Repeat for several datasets.",
)
def release_build(dataset_name, notes, allow_failed_assertions, allow_incomplete, exclude):
    """Build an immutable release artifact from dataset runs.

    Each dataset needs a successful or partial run, and a partial run as many
    successful units as its config's `min_unit_success` asks. Each dataset's
    statements are checked against the `assertions:` in its config, and entity
    references against the release. A failed `min` assertion fails the build;
    failed `max` assertions and broken references are logged and recorded in
    the release manifest.
    """
    try:
        release_id = run_release_build(
            dataset_name or None,
            notes=notes,
            allow_failed_assertions=allow_failed_assertions,
            allow_incomplete=allow_incomplete,
            exclude=exclude,
        )
        click.echo(f"Built release {release_id}")
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("release-publish")
@click.argument("release_id", type=int)
def release_publish(release_id):
    """Publish a built release into the read-only serving database."""
    try:
        run_release_publish(release_id)
    except Exception as e:
        log.exception(e)
        sys.exit(1)


@cli.command("release-list")
@click.option("--limit", type=int, default=20, show_default=True, help="Max releases")
def release_list(limit):
    """List recent releases and their statuses."""
    try:
        releases = list_releases(limit=limit)
        if not releases:
            click.echo("No releases found")
            return
        for release in releases:
            click.echo(
                f"{release.id}\t{release.status}\tcreated={release.created_at}"
                f"\tpublished={release.published_at or '-'}"
            )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


@cli.command("artifact-prune")
@click.option(
    "--keep-runs",
    type=click.IntRange(min=0),
    default=3,
    show_default=True,
    help="Latest runs of each dataset to keep, on top of those always kept",
)
@click.option(
    "--keep-releases",
    type=click.IntRange(min=0),
    default=2,
    show_default=True,
    help="Latest built or published releases to keep, on top of the published one",
)
@click.option("--yes", is_flag=True, default=False, help="Delete; without it, only list")
def artifact_prune(keep_runs, keep_releases, yes):
    """Delete the artifacts of old dataset runs and releases.

    Lists what it would delete unless given --yes. Always kept: the published
    release, releases still building, every run a kept release was built from,
    each dataset's latest successful run, the run the next crawl reads first_seen
    dates from, its latest crawl (for --retry-failed) and runs still running.
    The runs and releases stay in the database, with their artifacts marked
    deleted. Runs whose process is gone from this machine are first marked
    failed, with their files recorded.
    """
    try:
        close_dead_runs()
        plan = plan_prune(keep_runs=keep_runs, keep_releases=keep_releases)
        for run_id, reasons in sorted(plan.kept_runs.items()):
            log.info("Keeping run %s: %s", run_id, "; ".join(reasons))
        for release_id, reasons in sorted(plan.kept_releases.items()):
            log.info("Keeping release %s: %s", release_id, "; ".join(reasons))
        for line in plan.unfinished:
            click.echo(f"Kept, still unfinished or killed: {line}")
        click.echo(
            f"Keeping the artifacts of {_count(len(plan.kept_runs), 'run')} "
            f"and {_count(len(plan.kept_releases), 'release')}."
        )
        if not plan.artifacts:
            click.echo("Nothing to delete.")
            return
        owners: dict[tuple[str, int], list] = {}
        for artifact in plan.artifacts:
            owners.setdefault((artifact.owner, artifact.owner_id), []).append(artifact)
        verb = "Deleting" if yes else "Would delete"
        runs = sum(1 for owner, _ in owners if owner == "run")
        click.echo(
            f"{verb} {_count(len(plan.artifacts), 'artifact')} "
            f"({_format_bytes(plan.size_bytes)}) of {_count(runs, 'run')} "
            f"and {_count(len(owners) - runs, 'release')}:"
        )
        for (owner, owner_id), artifacts in owners.items():
            first = artifacts[0]
            name = f"{first.dataset_name} " if first.dataset_name else ""
            size = _format_bytes(sum(a.size_bytes for a in artifacts))
            click.echo(f"  {owner} {owner_id}\t{name}{first.status}\t{first.started_at}\t{size}")
        if not yes:
            click.echo("Nothing deleted. Run again with --yes to delete them.")
            return
        freed = apply_prune(plan)
        click.echo(
            f"Deleted {_count(len(plan.artifacts), 'artifact')}, {_format_bytes(freed)} freed."
        )
    except Exception as e:
        log.exception(e)
        sys.exit(1)


if __name__ == "__main__":
    cli()
