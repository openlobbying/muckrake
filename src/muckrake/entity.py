"""Entities made by crawlers, which report the values they can't keep.

followthemoney cleans every value added to an entity with its property's type,
and drops a value the type can't interpret (a date like ``31.02.2020``, a
malformed URL, an unknown country) without a word. It also accepts values longer
than the type's ``max_length``, which downstream databases with fixed column
lengths then refuse, failing a whole publish. ``CrawlEntity`` records both as
completeness warnings on the crawl (``Dataset.warn_incomplete``), so the run
finishes ``partial`` and counts them by reason instead of losing data silently.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from followthemoney import Dataset as FTMDataset
from followthemoney.property import Property
from followthemoney.proxy import P
from followthemoney.statement.entity import StatementEntity
from followthemoney.value import Values, string_list

if TYPE_CHECKING:
    from muckrake.dataset import Dataset

# Fixed reasons, so the run's stats count them.
REJECTED = "value rejected by its type"
TOO_LONG = "value too long for its type"
# The ``origin`` of a statement whose value a ``type.<name>`` lookup gave.
LOOKUP = "lookup"

# How much of a value a warning quotes: enough to recognise it in the source,
# without copying a 70,000-character text into the logs and run stats.
QUOTE_LENGTH = 200


class CrawlEntity(StatementEntity):
    """A ``StatementEntity`` that reports the values it drops to its crawl.

    ``Dataset.make`` returns these. A value its property type rejects is dropped
    and recorded as "value rejected by its type"; a value longer than the type's
    ``max_length`` is dropped and recorded as "value too long for its type".

    A crawler that deliberately passes values through the type as a filter (to
    keep only the tokens of a free-text field that parse as emails, say) passes
    ``strict=False`` to ``add`` or ``set``: values the type rejects are then
    dropped silently, as in followthemoney. Over-long values are still reported,
    since no crawler means to drop those.

    A ``type.<type name>`` lookup in the dataset's ``config.yml`` maps a known
    bad value before cleaning (``31.02.2020`` to ``2020-02-29``, say): the
    statements it gives have ``origin="lookup"`` and the source's value as
    ``original_value``, and a value it maps to nothing is dropped without a
    warning, as the config decided.

    Without a ``runner`` (an entity built by followthemoney itself, e.g. via
    ``from_statements``) it behaves exactly like ``StatementEntity``.
    """

    def __init__(
        self,
        dataset: FTMDataset,
        data: dict[str, Any],
        cleaned: bool = True,
        runner: Dataset | None = None,
    ) -> None:
        # Set before the parent constructor, which may add properties from ``data``.
        self.runner = runner
        super().__init__(dataset, data, cleaned=cleaned)

    def clone(self) -> Self:
        cloned = super().clone()
        cloned.runner = self.runner
        return cloned

    def add(
        self,
        prop: P,
        values: Values,
        cleaned: bool = False,
        quiet: bool = False,
        fuzzy: bool = False,
        format: str | None = None,
        lang: str | None = None,
        original_value: str | None = None,
        origin: str | None = None,
        external: bool = False,
        strict: bool = True,
    ) -> None:
        # followthemoney's ``add``, passing ``strict`` through to ``unsafe_add``.
        prop_name = self._prop_name(prop, quiet=quiet)
        if prop_name is None:
            return
        prop_ = self.schema.properties[prop_name]
        for value in string_list(values, sanitize=not cleaned):
            self.unsafe_add(
                prop_,
                value,
                cleaned=cleaned,
                fuzzy=fuzzy,
                format=format,
                quiet=quiet,
                lang=lang,
                original_value=original_value,
                origin=origin,
                external=external,
                strict=strict,
            )

    def set(
        self,
        prop: P,
        values: Values,
        cleaned: bool = False,
        quiet: bool = False,
        fuzzy: bool = False,
        format: str | None = None,
        lang: str | None = None,
        original_value: str | None = None,
        origin: str | None = None,
        external: bool = False,
        strict: bool = True,
    ) -> None:
        prop_name = self._prop_name(prop, quiet=quiet)
        if prop_name is None:
            return
        self._statements.pop(prop_name, None)
        self.add(
            prop,
            values,
            cleaned=cleaned,
            quiet=quiet,
            fuzzy=fuzzy,
            format=format,
            lang=lang,
            original_value=original_value,
            origin=origin,
            external=external,
            strict=strict,
        )

    def unsafe_add(
        self,
        prop: Property,
        value: str | None,
        cleaned: bool = False,
        fuzzy: bool = False,
        format: str | None = None,
        quiet: bool = False,
        schema: str | None = None,
        dataset: str | None = None,
        seen: str | None = None,
        lang: str | None = None,
        original_value: str | None = None,
        origin: str | None = None,
        external: bool = False,
        strict: bool = True,
    ) -> str | None:
        # Empty values and stub properties are the parent's business: it ignores
        # the first and refuses (or, when quiet, ignores) the second.
        if self.runner is not None and value and not prop.stub and not cleaned:
            # A ``type.<name>`` lookup in the dataset's config fixes a known bad
            # value once, before cleaning: it maps the value to others (perhaps
            # none, dropping it as the config decided), each marked as a lookup's.
            lookup = self.runner.lookups.get(f"type.{prop.type.name}")
            result = lookup.match(value) if lookup is not None else None
            if result is not None:
                added = None
                for mapped in result.values:
                    added = self._checked_add(
                        prop,
                        mapped,
                        fuzzy=fuzzy,
                        format=format,
                        quiet=quiet,
                        schema=schema,
                        dataset=dataset,
                        seen=seen,
                        lang=lang,
                        original_value=original_value or value,
                        origin=LOOKUP,
                        external=external,
                        strict=strict,
                    )
                return added
        return self._checked_add(
            prop,
            value,
            cleaned=cleaned,
            fuzzy=fuzzy,
            format=format,
            quiet=quiet,
            schema=schema,
            dataset=dataset,
            seen=seen,
            lang=lang,
            original_value=original_value,
            origin=origin,
            external=external,
            strict=strict,
        )

    def _checked_add(
        self,
        prop: Property,
        value: str | None,
        cleaned: bool = False,
        fuzzy: bool = False,
        format: str | None = None,
        quiet: bool = False,
        schema: str | None = None,
        dataset: str | None = None,
        seen: str | None = None,
        lang: str | None = None,
        original_value: str | None = None,
        origin: str | None = None,
        external: bool = False,
        strict: bool = True,
    ) -> str | None:
        """Clean a value as the parent would, report it if dropped, then add it."""
        if self.runner is not None and value and not prop.stub:
            # The same cleaning the parent does, done here to see its result.
            clean = (
                value
                if cleaned
                else prop.type.clean_text(value, proxy=self, fuzzy=fuzzy, format=format)
            )
            if clean is None:
                if strict:
                    self._warn(REJECTED, prop, value)
                return None
            max_length = prop.type.max_length
            if len(clean) > max_length:
                self._warn(TOO_LONG, prop, clean, length=len(clean), max_length=max_length)
                return None
            original_value = original_value or value
            value, cleaned = clean, True
        return super().unsafe_add(
            prop,
            value,
            cleaned=cleaned,
            fuzzy=fuzzy,
            format=format,
            quiet=quiet,
            schema=schema,
            dataset=dataset,
            seen=seen,
            lang=lang,
            original_value=original_value,
            origin=origin,
            external=external,
        )

    def _warn(self, reason: str, prop: Property, value: str, **context: Any) -> None:
        assert self.runner is not None
        self.runner.warn_incomplete(
            reason,
            entity=self.id,
            schema=self.schema.name,
            prop=prop.name,
            type=prop.type.name,
            value=value[:QUOTE_LENGTH],
            **context,
        )
