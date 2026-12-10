"""access.yml: admins, groups, the rule of each restricted space and the row filters, and the functions that decide
who sees what."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from .registry import Dashboard, Space

TOP_KEYS = {"admins", "groups", "spaces", "row_filters"}
RULE_KEYS = {"allow", "deny", "export"}
ROW_FILTER_KEYS = {"datasets", "values", "unmatched"}
COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# A dataset name, or `<dashboard>/<dataset>`, spelled as registry.SLUG_RE and registry.DATASET_RE allow.
DATASET_REF_RE = re.compile(r"^(?:[a-z0-9][a-z0-9-]*/)?[a-z][a-z0-9_]*$")
GROUP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
EMAIL_RE = re.compile(r"^[^@\s*]+@[^@\s*]+\.[^@\s*]+$")
DOMAIN_RE = re.compile(r"^@[^@\s*]+\.[^@\s*]+$")
TOKEN_RE = re.compile(r"^[a-z0-9-]+\.access$")


class AccessError(ValueError):
    pass


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated explicit key in any mapping; a merge key may be overridden."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                key = self.construct_object(key_node, deep=True)
                try:
                    duplicate = key in seen
                    seen.add(key)
                except TypeError:
                    raise AccessError(
                        f"unsupported mapping key {key!r} (line {key_node.start_mark.line + 1})"
                    ) from None
                if duplicate:
                    raise AccessError(f"key '{key}' appears twice (line {key_node.start_mark.line + 1})")
        return super().construct_mapping(node, deep)


@dataclass(frozen=True)
class Rule:
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowFilter:
    """The rows of `datasets` a person may read: those whose `column` is one of the values listed for the entries
    matching them. `datasets` holds dataset names (in every dashboard) and `<slug>/<dataset>`. Someone no entry
    matches reads no rows (`unmatched: deny`) or every row (`unmatched: all`)."""

    column: str
    datasets: tuple[str, ...]
    values: tuple[tuple[str, tuple[Any, ...]], ...]
    unmatched: str = "deny"

    def applies(self, slug: str, dataset: str) -> bool:
        return dataset in self.datasets or f"{slug}/{dataset}" in self.datasets


def _normalise(entry: str) -> str:
    """Lowercase an entry; `*@domain` is written `@domain`."""
    entry = entry.strip().lower()
    return entry[1:] if entry.startswith("*@") else entry


def matches(entry: str, identity: str) -> bool:
    """One non-group entry against an identity: a domain matches the part after the last `@`, the rest by equality."""
    identity = identity.strip().lower()
    entry = _normalise(entry)
    if entry.startswith("@"):
        return "@" in identity and identity.rsplit("@", 1)[1] == entry[1:]
    return entry == identity


@dataclass(frozen=True)
class Access:
    admins: tuple[str, ...] = ()
    groups: dict[str, tuple[str, ...]] = field(default_factory=dict)
    spaces: dict[str, Rule] = field(default_factory=dict)
    # Spaces whose dashboards show no "Download data" menu (`export: false` in their rule).
    no_export: frozenset[str] = frozenset()
    row_filters: tuple[RowFilter, ...] = ()
    _members: dict[str, frozenset[str]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name in self.groups:
            object.__setattr__(self, "_members", {**self._members, name: self._expand(name, ())})

    def _expand(self, group: str, seen: tuple[str, ...]) -> frozenset[str]:
        if group in seen:
            return frozenset()
        out: set[str] = set()
        for entry in self.groups[group]:
            if entry in self.groups:
                out |= self._expand(entry, (*seen, group))
            else:
                out.add(entry)
        return frozenset(out)

    @property
    def restricted(self) -> list[str]:
        return sorted(self.spaces)

    def members(self, entry: str) -> frozenset[str]:
        """The plain entries behind a group, nested groups included, or the entry itself."""
        if entry in self._members:
            return self._members[entry]
        return frozenset({entry})

    def _hit(self, entries: Iterable[str], identity: str) -> bool:
        return any(matches(m, identity) for entry in entries for m in self.members(entry))

    def is_admin(self, identity: str) -> bool:
        return self._hit(self.admins, identity)

    def visible_spaces(self, identity: str | None, space_names: Iterable[str]) -> frozenset[str]:
        names = frozenset(space_names)
        if identity is None or self.is_admin(identity):
            return names
        out = set()
        for name in names:
            rule = self.spaces.get(name)
            if rule is None:
                out.add(name)
            elif (not rule.allow or self._hit(rule.allow, identity)) and not self._hit(rule.deny, identity):
                out.add(name)
        return frozenset(out)

    def can_open(self, identity: str | None, dashboard: Dashboard) -> bool:
        return dashboard.space in self.visible_spaces(identity, {dashboard.space})

    def can_export(self, identity: str | None, dashboard: Dashboard) -> bool:
        """Whether the page offers "Download data": off in a space whose rule says `export: false`, except for
        admins. The rows are in the browser either way, so this hides a menu and protects nothing."""
        if dashboard.space not in self.no_export:
            return True
        return identity is not None and self.is_admin(identity)

    def _allowed(self, row_filter: RowFilter, identity: str) -> tuple[Any, ...] | None:
        """The values of the filter's matching entries, in order and each once; None when no entry matches."""
        out: dict[Any, None] = {}
        hit = False
        for entry, values in row_filter.values:
            if self._hit((entry,), identity):
                hit = True
                out.update(dict.fromkeys(values))
        return tuple(out) if hit else None

    def row_scope(self, identity: str | None, slug: str, dataset: str) -> dict[str, tuple[Any, ...]] | None:
        """The rows of a dataset a person may read, as column → allowed values; an empty tuple allows no row. None
        when nothing restricts them: an admin, no identity (auth mode none), or no row filter on the dataset that
        covers them."""
        if identity is None or self.is_admin(identity):
            return None
        scope: dict[str, tuple[Any, ...]] = {}
        for row_filter in self.row_filters:
            if not row_filter.applies(slug, dataset):
                continue
            allowed = self._allowed(row_filter, identity)
            if allowed is not None:
                scope[row_filter.column] = allowed
            elif row_filter.unmatched == "deny":
                scope[row_filter.column] = ()
        return scope or None

    def row_filtered_for(self, identity: str | None, slug: str, dataset: str) -> bool:
        """Whether a row filter restricts the person on this dataset. Such a person reads it only through views, which
        keep their rows, and learns neither its row count nor its refresh error text."""
        return self.row_scope(identity, slug, dataset) is not None

    def row_restricted(self, identity: str | None) -> bool:
        """Whether some row filter covers the person: an entry matches them, or they are unmatched and it denies."""
        if identity is None or self.is_admin(identity):
            return False
        return any(f.unmatched == "deny" or self._allowed(f, identity) is not None for f in self.row_filters)

    def required_columns(self, dashboards: dict[str, Dashboard]) -> dict[tuple[str, str], frozenset[str]]:
        """The columns each row-filtered dataset must have, by (dashboard slug, dataset)."""
        out: dict[tuple[str, str], frozenset[str]] = {}
        for slug, dashboard in dashboards.items():
            for name in dashboard.datasets:
                columns = frozenset(f.column for f in self.row_filters if f.applies(slug, name))
                if columns:
                    out[(slug, name)] = columns
        return out

    def unknown_row_datasets(self, dashboards: dict[str, Dashboard], every_dashboard: bool) -> list[str]:
        """The `row_filters.<column> lists <entry>, which is no dataset` problems among `dashboards`. A
        `<dashboard>/<dataset>` entry is checked when its dashboard is loaded, a bare name only when
        `every_dashboard` says no dashboard was left out."""
        problems = []
        for row_filter in self.row_filters:
            for listed in row_filter.datasets:
                slug, _, name = listed.rpartition("/")
                if slug:
                    known = slug in dashboards and name in dashboards[slug].datasets
                    checked = slug in dashboards or every_dashboard
                else:
                    known = any(name in d.datasets for d in dashboards.values())
                    checked = every_dashboard
                if checked and not known:
                    problems.append(f"row_filters.{row_filter.column} lists {listed}, which is no dataset")
        return problems

    def row_filtered(self, dashboard: Dashboard) -> list[str]:
        """The datasets of the dashboard some row filter lists, in the dashboard's order."""
        return [name for name in dashboard.datasets if any(f.applies(dashboard.slug, name) for f in self.row_filters)]

    def whole_row_datasets(self, dashboards: dict[str, Dashboard]) -> list[str]:
        """The `<slug>: row_filters.<column> lists <dataset>, which is serve: browser` problems among `dashboards`.
        A browser dataset goes to the page whole, and the transforms and alerts that read it see every row, so no
        row filter holds on one."""
        problems = []
        for row_filter in self.row_filters:
            for dashboard in dashboards.values():
                for name, dataset in dashboard.datasets.items():
                    if dataset.serve == "browser" and row_filter.applies(dashboard.slug, name):
                        problems.append(
                            f"{dashboard.slug}: row_filters.{row_filter.column} lists {name}, which is serve: browser"
                        )
        return problems

    def _show(self, entry: str, seen: tuple[str, ...] = ()) -> str:
        if entry not in self.groups or entry in seen:
            return entry
        inner = ", ".join(self._show(e, (*seen, entry)) for e in self.groups[entry])
        return f"{entry} ({inner})"

    def describe(self, spaces: dict[str, Space], space_of: dict[str, str]) -> list[str]:
        """The `spaces:` and `admins:` lines `dashsmith validate` prints; space_of maps each dashboard slug to its
        space."""
        lines = ["spaces:"]
        pad = " " * 13
        for name in sorted(spaces, key=lambda n: (spaces[n].order, spaces[n].title.lower(), n)):
            slugs = ", ".join(sorted(slug for slug, space in space_of.items() if space == name))
            rule = self.spaces.get(name)
            lines.append(f"  {name:<10} {'rule' if rule else 'open':<11} {slugs}".rstrip())
            if rule:
                if rule.allow:
                    lines.append(f"{pad}allow: " + ", ".join(self._show(e) for e in rule.allow))
                if rule.deny:
                    lines.append(f"{pad}deny:  " + ", ".join(self._show(e) for e in rule.deny))
            if name in self.no_export:
                lines.append(f"{pad}export: off")
        if self.admins:
            lines.append("admins: " + ", ".join(self._show(e) for e in self.admins))
        return lines


def load_access(path: Path, space_names: set[str], auth_mode: str | None = None) -> Access:
    """Read access.yml; a missing or empty file opens every space. `auth_mode` is dashsmith.yml's: row filters need
    a signed-in person, so they are an error under `none`; None skips that check (`dashsmith export`, which leaves
    row-filtered dashboards out). Raises AccessError listing every problem."""
    if not path.exists():
        return Access()
    try:
        raw = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)  # noqa: S506 (SafeLoader subclass)
    except AccessError as e:
        raise AccessError(f"{path.name}: {e}") from e
    except yaml.YAMLError as e:
        raise AccessError(f"{path.name}: not valid YAML: {e}") from e
    if raw is None:
        return Access()
    if not isinstance(raw, dict):
        raise AccessError(f"{path.name}: must be a mapping")

    errors: list[str] = []
    for key in raw:
        if key not in TOP_KEYS and not (isinstance(key, str) and key.startswith("x-")):
            errors.append(f"{path.name}: unknown top-level key '{key}'")

    # An absent or empty (`groups:`) section is empty; any other value must be a mapping.
    raw_groups = {} if raw.get("groups") is None else raw["groups"]
    groups: dict[str, tuple[str, ...]] = {}
    if not isinstance(raw_groups, dict):
        errors.append("groups: must be a mapping of name to list")
        raw_groups = {}
    for name in raw_groups:
        if not isinstance(name, str) or not GROUP_NAME_RE.match(name):
            errors.append(f"groups: '{name}' is not a valid group name (lowercase letters, digits, '-' and '_')")
    defined = {n for n in raw_groups if isinstance(n, str) and GROUP_NAME_RE.match(n)}

    def entries(where: str, value: object) -> tuple[str, ...]:
        if not isinstance(value, list) or not value:
            errors.append(f"{where}: must be a non-empty list")
            return ()
        out = []
        for item in value:
            if not isinstance(item, str):
                errors.append(f"{where}: '{item}' is not a string")
                continue
            entry = _normalise(item)
            if entry in defined or EMAIL_RE.match(entry) or DOMAIN_RE.match(entry) or TOKEN_RE.match(entry):
                out.append(entry)
            else:
                errors.append(f"{where}: '{item}' is neither a defined group, an email, '@domain' nor '<id>.access'")
        return tuple(out)

    for name, value in raw_groups.items():
        if isinstance(name, str) and name in defined:
            groups[name] = entries(f"groups.{name}", value)

    admins: tuple[str, ...] = ()
    if raw.get("admins") is not None:
        admins = entries("admins", raw["admins"])

    spaces: dict[str, Rule] = {}
    no_export: set[str] = set()
    raw_spaces = {} if raw.get("spaces") is None else raw["spaces"]
    if not isinstance(raw_spaces, dict):
        errors.append("spaces: must be a mapping of space name to rule")
        raw_spaces = {}
    for name, value in raw_spaces.items():
        where = f"spaces.{name}"
        if name not in space_names:
            errors.append(f"{where}: no space folder named '{name}'")
        if isinstance(value, list):
            value = {"allow": value}
        if not isinstance(value, dict) or not value:
            errors.append(f"{where}: must be a non-empty list or a mapping with allow, deny and/or export")
            continue
        if "export" in value:
            if not isinstance(value["export"], bool):
                errors.append(f"{where}.export: must be true or false")
            elif value["export"] is False and name in space_names:
                no_export.add(name)
        for key in value:
            if key not in RULE_KEYS:
                errors.append(f"{where}: unknown key '{key}' (allowed: allow, deny, export)")
        allow = entries(f"{where}.allow", value["allow"]) if "allow" in value else ()
        deny = entries(f"{where}.deny", value["deny"]) if "deny" in value else ()
        if name in space_names and (allow or deny):
            spaces[name] = Rule(allow=allow, deny=deny)

    row_filters = _row_filters(raw.get("row_filters"), entries, errors)
    if row_filters and auth_mode == "none":
        errors.append("row_filters needs auth: auth.mode is none")

    # Cycles: depth-first over group-to-group edges.
    state: dict[str, int] = {}

    def visit(group: str, stack: tuple[str, ...]) -> None:
        if state.get(group) == 2:
            return
        if state.get(group) == 1:
            errors.append("groups: cycle " + " -> ".join((*stack[stack.index(group) :], group)))
            return
        state[group] = 1
        for entry in groups[group]:
            if entry in groups:
                visit(entry, (*stack, group))
        state[group] = 2

    for group in groups:
        visit(group, ())

    if errors:
        raise AccessError("\n".join(errors))
    return Access(admins=admins, groups=groups, spaces=spaces, no_export=frozenset(no_export), row_filters=row_filters)


def _row_value(value: Any) -> bool:
    return isinstance(value, str | int | float | date) and not isinstance(value, bool)


def _row_filters(raw: object, entries, errors: list[str]) -> tuple[RowFilter, ...]:
    """The `row_filters:` section; problems go to `errors`. `entries` checks the entries of a list as space rules
    do."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        errors.append("row_filters: must be a mapping of column name to filter")
        return ()
    out = []
    for column, body in raw.items():
        where = f"row_filters.{column}"
        if not isinstance(column, str) or not COLUMN_RE.match(column):
            errors.append(f"row_filters: '{column}' is not a column name (letters, digits and '_')")
            continue
        if not isinstance(body, dict):
            errors.append(f"{where}: must be a mapping with datasets, values and unmatched")
            continue
        for key in body:
            if key not in ROW_FILTER_KEYS:
                errors.append(f"{where}: unknown key '{key}' (allowed: datasets, values, unmatched)")
        datasets = body.get("datasets")
        if not datasets:
            errors.append(f"{where}.datasets is required")
            datasets = []
        elif not isinstance(datasets, list):
            errors.append(f"{where}.datasets: must be a list of dataset names")
            datasets = []
        for name in datasets:
            if not isinstance(name, str) or not DATASET_REF_RE.match(name):
                errors.append(f"{where}.datasets: '{name}' is neither a dataset name nor '<dashboard>/<dataset>'")
        unmatched = body.get("unmatched", "deny")
        if unmatched not in ("deny", "all"):
            errors.append(f"{where}.unmatched: must be deny or all")
        raw_values = {} if body.get("values") is None else body["values"]
        if not isinstance(raw_values, dict):
            errors.append(f"{where}.values: must be a mapping of entry to a list of values")
            raw_values = {}
        values = []
        for entry, listed in raw_values.items():
            checked = entries(f"{where}.values", [entry])
            if not isinstance(listed, list):
                errors.append(f"{where}.values.{entry}: must be a list of values")
                continue
            bad = [v for v in listed if not _row_value(v)]
            for v in bad:
                errors.append(f"{where}.values.{entry}: '{v}' is not a string, number or date")
            if checked and not bad:
                values.append((checked[0], tuple(listed)))
        out.append(
            RowFilter(
                column=column,
                datasets=tuple(n for n in datasets if isinstance(n, str)),
                values=tuple(values),
                unmatched=unmatched,
            )
        )
    return tuple(out)
