"""Named-index policy for HyperTable materializations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hypergraph.materialization._branch_registry import load_branch_records
from hypergraph.materialization._commit import DeclaredColumns, drop_superseded_hits, fill_nulls
from hypergraph.materialization._exclude import require_stored, stored_spec
from hypergraph.materialization._provenance import Provenance
from hypergraph.materialization._schema import PARENT_LINK_COLUMN, TableSpec, is_internal_column


def _where_predicate(where: Any) -> list[tuple[str, str, Any]]:
    if where is None:
        return []
    if isinstance(where, dict):
        return [(key, "eq", value) for key, value in where.items()]
    return list(where)


@dataclass(frozen=True)
class BranchIndexBinding:
    branch: str
    on: str
    recipe_fingerprint: str | None
    artifact_lineage: str


class IndexPolicy:
    """Own persisted named-index validation, freshness, and query policy."""

    def __init__(self, store: Any, spec: TableSpec, provenance: Provenance, columns: DeclaredColumns):
        self._store = store
        self._spec = spec
        self._provenance = provenance
        self._columns = columns

    def _resolve_table(self, on: str | None) -> TableSpec:
        if on is None or on == self._spec.name:
            return self._spec
        for child_spec in self._spec.children:
            if child_spec.name == on:
                return child_spec
        known = [self._spec.name, *(child_spec.name for child_spec in self._spec.children)]
        raise ValueError(f"unknown table {on!r} for index; expected one of {known}")

    def _row_key(self, table: str) -> tuple[str, ...] | None:
        """The columns that identify one logical row of an indexed table, or ``None`` for a table no spec or branch names."""
        if table == self._spec.name:
            return (self._spec.identity,)
        identities = {child_spec.name: child_spec.identity for child_spec in self._spec.children}
        for record in load_branch_records(self._store, self._spec.name).values():
            identities.update((grain.physical_table, grain.identity) for grain in record.grains.values())
        return (PARENT_LINK_COLUMN, identities[table]) if table in identities else None

    def _recipe_fingerprint(self, spec: TableSpec, vector: str) -> str | None:
        for column in self._provenance.derived_columns(spec):
            if column.name == vector and column.produced_by is not None:
                return self._provenance.column_recipe(column)
        return None

    def _queryable_columns(self, spec: TableSpec) -> set[str]:
        columns = {column.name for column in spec.columns if column.role != "internal"}
        root = stored_spec(self._spec)
        physical = self._store.open(root, root.children).get(spec.name, [])
        columns.update(name for name in physical if not is_internal_column(name))
        return columns - spec.excluded

    @staticmethod
    def _index_columns(index_spec: Mapping[str, object]) -> set[str]:
        filtered = [column for column, _operator, _value in _where_predicate(index_spec.get("rows"))]
        return {str(column) for column in (index_spec["vector"], index_spec.get("text"), *filtered) if column is not None}

    def require_stored_columns(self, verb: str) -> None:
        """Refuse a write while a saved index or branch uses a column the table no longer stores: the write would empty it."""
        tables = {spec.name: spec.excluded for spec in (self._spec, *self._spec.children) if spec.excluded}
        if not tables or not self._store.supports_manifests():
            return
        for name, index_spec in self._load().items():
            if used := sorted(self._index_columns(index_spec) & tables.get(index_spec["on"], frozenset())):
                self._refuse_write(verb, f"index {name!r}", used, f"drop_index({name!r}), or ")
        for name, record in load_branch_records(self._store, self._spec.name).items():
            for grain in record.grains.values():
                physical = {artifact.physical for artifact in grain.columns.values()}
                if used := sorted(physical & tables.get(grain.physical_table, frozenset())):
                    self._refuse_write(verb, f"branch {name!r}", used, "")

    def _refuse_write(self, verb: str, user: str, columns: list[str], drop: str) -> None:  # type: ignore[valid-type]
        raise ValueError(
            f"{verb} cannot write table {self._spec.name!r} while {user} uses a column it does not store.\n\n"
            f"Columns: {', '.join(columns)}\n\n"
            "The older rows still hold its values, and this write would clear them.\n\n"
            f"How to fix: {drop}take {columns[0]!r} out of exclude= and drop ephemeral=True."
        )

    def _load(self) -> dict[str, dict[str, Any]]:
        manifest = self._store.load_manifest(self._spec.name) or {}
        return dict(manifest.get("indexes", {}))

    def _save(self, indexes: dict[str, dict[str, Any]]) -> None:
        manifest = self._store.load_manifest(self._spec.name) or {}
        manifest["indexes"] = indexes
        self._store.save_manifest(self._spec.name, manifest)

    def _require_manifests(self) -> None:
        if not self._store.supports_manifests():
            raise NotImplementedError(
                f"{type(self._store).__name__} does not support manifests (save_manifest/load_manifest), "
                "so it cannot persist named indexes. Implement both manifest hooks to support "
                "create_index, or use a store that does (e.g. LanceDBStore with a local path)."
            )

    @staticmethod
    def _validate_columns(
        table: str,
        columns: set[str],
        *,
        rows: Any,
        text: str | None,
        vector: str,
    ) -> None:
        for label, column in (("vector", vector), ("text", text)):
            if column is not None and column not in columns:
                raise ValueError(f"{label} column {column!r} does not exist on table {table!r}; known columns: {sorted(columns)}")
        for column, _operator, _value in _where_predicate(rows):
            if column not in columns:
                raise ValueError(f"rows filter column {column!r} does not exist on table {table!r}; known columns: {sorted(columns)}")

    def _persist(self, name: str, index_spec: dict[str, Any]) -> dict[str, Any]:
        indexes = self._load()
        indexes[name] = index_spec
        self._save(indexes)
        return dict(index_spec)

    def create(
        self,
        name: str,
        *,
        on: str | None,
        rows: Any,
        text: str | None,
        vector: str | None,
        _branch: BranchIndexBinding | None = None,
    ) -> dict[str, Any]:
        self._require_manifests()
        if vector is None:
            raise ValueError("create_index requires vector=<column>: v1 indexes are vector-search specs")
        if _branch is None:
            spec = self._resolve_table(on)
            table_name = spec.name
            filtered = [column for column, _operator, _value in _where_predicate(rows)]
            require_stored("HyperTable.create_index()", spec, [vector, *([] if text is None else [text]), *filtered])
            columns = self._queryable_columns(spec)
            recipe_fingerprint = self._recipe_fingerprint(spec, vector)
        else:
            table_name = _branch.on
            columns = set(self._store.column_names(table_name))
            recipe_fingerprint = _branch.recipe_fingerprint
        self._validate_columns(table_name, columns, rows=rows, text=text, vector=vector)
        index_spec = {
            "name": name,
            "on": table_name,
            "rows": rows,
            "text": text,
            "vector": vector,
            "recipe_fingerprint": recipe_fingerprint,
        }
        if _branch is not None:
            index_spec["materialization_branch"] = _branch.branch
            index_spec["artifact_lineage"] = _branch.artifact_lineage
        return self._persist(name, index_spec)

    def list(self) -> list[dict[str, Any]]:
        specs = []
        for index_spec in self._load().values():
            branch = index_spec.get("materialization_branch")
            if branch is not None:
                record = load_branch_records(self._store, self._spec.name).get(branch)
                branch_is_current = bool(
                    record
                    and any(
                        grain.physical_table == index_spec.get("on")
                        and any(
                            artifact.physical == index_spec.get("vector") and artifact.lineage == index_spec.get("artifact_lineage")
                            for artifact in grain.columns.values()
                        )
                        for grain in record.grains.values()
                    )
                )
                specs.append({**index_spec, "current": branch_is_current})
            else:
                spec = self._resolve_table(index_spec.get("on"))
                current_recipe = self._recipe_fingerprint(spec, index_spec["vector"])
                specs.append({**index_spec, "current": current_recipe == index_spec.get("recipe_fingerprint")})
        return specs

    def drop(self, name: str) -> None:
        indexes = self._load()
        if name not in indexes:
            raise KeyError(f"no index named {name!r}")
        del indexes[name]
        self._save(indexes)

    def search(
        self,
        query_vector: list[float],  # type: ignore[valid-type]
        *,
        index: str,
        limit: int,
        where: Any,
    ) -> tuple[TableSpec | None, list[dict[str, Any]]]:  # type: ignore[valid-type]
        """The hits, and the table they are rows of: ``None`` for one that only a branch has."""
        indexes = self._load()
        if index not in indexes:
            raise KeyError(f"no index named {index!r}; known indexes: {sorted(indexes)}")
        index_spec = indexes[index]
        table = next((spec for spec in (self._spec, *self._spec.children) if spec.name == index_spec["on"]), None)
        if table is not None:
            filtered = [column for column, _operator, _value in _where_predicate(where)]
            require_stored("HyperTable.search()", table, [*self._index_columns(index_spec), *filtered])
        combined_where = [*_where_predicate(index_spec.get("rows")), *_where_predicate(where)]
        row_key = self._row_key(index_spec["on"])
        missing = self._columns.missing_names(index_spec["on"])
        window = limit
        while True:
            hits = self._store.search(
                index_spec["on"],
                query_vector=list(query_vector),
                vector_column=index_spec["vector"],
                where=combined_where or None,
                limit=window,
            )
            current = hits if row_key is None else drop_superseded_hits(self._store, index_spec["on"], row_key, hits)
            if len(current) >= limit or len(hits) < window:
                return table, fill_nulls(current[:limit], missing)
            window *= 2
