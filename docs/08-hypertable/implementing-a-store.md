# Implementing a HyperTable store

`TableStore` is the synchronous persistence boundary beneath HyperTable and
plain `Table`. The graph runner may be synchronous or asynchronous; the store
contract remains synchronous.

Use a shipped store unless you are adapting another database:

```python
from hypergraph.materialization import LanceDBStore, SqliteTableStore

store = LanceDBStore("./data")             # needs the [materialization] extra; a folder or an object-store address
store = SqliteTableStore("./data/app.db")  # stdlib sqlite3; ":memory:" by default
```

## Shipped stores

| | `LanceDBStore(path)` | `SqliteTableStore(path=":memory:")` |
|---|---|---|
| Backend | LanceDB folder, or an `s3://`, `gs://` or `az://` address (`[materialization]` extra) | one SQLite file, or one in-memory database per instance |
| Vector `search()` | yes | no |
| Manifests (named indexes, `HyperTable.attach`) | yes in a folder; no in an object store | no; using them fails loudly, naming the store |
| `Table.update`, `Table.update_many` | one `merge_insert`. Superseded rows, new columns and a vector column's length are commits of their own before it, made after every value is checked | one transaction, new columns included |
| `as_table(..., keep_history=True)` | not yet; refused, naming `SqliteTableStore` | yes: each version is one transaction, across threads and processes |
| `compare_and_set` | in a folder, atomic across threads and processes (`flock`); in an object store, `NotImplementedError` | atomic across threads and processes (one transaction) |
| List, struct and other non-scalar cells | native Arrow columns | JSON text, decoded on read |
| A value that does not match its column's type | converts some (2.0 → 2 in int64, str → bytes in large_binary, True → 1.0 in float64); `TypeError` for a fraction in an int column, such as 2.5; raises an Arrow error on others, such as int into utf8, int into bool, bool into int64 | `TypeError` for each of those, and nothing from the call is written; an int is stored in a float64 column as a float, and a JSON column takes any JSON-serializable value |
| A `list[float]` column | float32: a vector reads back rounded (0.1 → 0.10000000149011612) | JSON: reads back the float64 values written |
| NaN in a float column | reads back NaN | reads back `None` (SQLite stores NaN as NULL) |

Both need pyarrow, which `Table` and `HyperTable` already import.
`SqliteTableStore` never imports lancedb. Its threads share one connection,
so a read waits while that store is writing; a file store runs in WAL mode and
waits up to 30 seconds for another process's write. Call `close()` when you are
done with it. `Table.append()` checks for the identity and then writes, so it
is not atomic on either store; use `compare_and_set` when two writers can race.

### `LanceDBStore` on an object store

`LanceDBStore(path, *, storage_options=None)` passes an `s3://`, `gs://` or
`az://` address and its `storage_options` to LanceDB unchanged. Nothing is
written to the local disk.

**A table there takes one serialized writer.** Two writers that add a column,
pick the next write generation or remove older rows at the same time are not
kept apart, so run one writing process per table and let its writes follow each
other. Readers need no such care. `compare_and_set` and manifests are refused
rather than offered without that guarantee.

A table is created only when the listing says it is absent. A listing or an open
that is denied, or a table that is corrupt, raises and never replaces the table.
The first connection adds LanceDB's own small `__manifest` catalog beside the
tables. A reader whose credentials cannot write works without it.

## Required methods

A store subclasses `TableStore` and implements:

```python
class TableStore(ABC):
    def open(self, spec, children) -> dict[str, list[str]]: ...
    def count(self, table_name: str) -> int: ...
    def read_rows(
        self,
        table_name: str,
        where=None,
        *,
        limit: int | None = None,
        columns: list[str] | None = None,
    ) -> list[dict]: ...
    def read_one(
        self,
        table_name: str,
        identity_column: str,
        identity_value,
        *,
        columns: list[str] | None = None,
    ) -> dict | None: ...
    def write_rows(self, table_name: str, rows: list[dict]) -> None: ...
    def delete_rows(self, table_name: str, where) -> int: ...
    def max_write_gen(self, table_name: str) -> int: ...
    def evolve_schema(self, table_name: str, new_columns: dict) -> list[str]: ...
```

`open()` receives analyzed root and child table specifications. It ensures the
physical tables exist and returns their column names. When `column_names()`
reports a stored root but not one of its child tables, HyperTable leaves that
child out and opens it on its first write, so until then a read or a delete of
it finds no rows.

`write_rows` may receive keys that are not physical columns (a mapped item's
field that no child node consumes, for example); a schema'd store ignores them.

A column declared as a Pydantic model or a dataclass arrives as an Arrow struct
type, and its values as plain dicts. A list of them is a list of structs. Return
the same plain data from both read methods.

## Predicates

`where` is a sequence of `(column, operator, value)` tuples. Implement `eq`,
`ne`, `lt`, `lte`, `gt`, `gte`, and `in`. Multiple predicates are combined
with AND. An `in` with an empty list matches no row; build no `IN ()` for it,
which many backends reject.

The physical child relationship uses `_parent_id`; HyperTable translates the
public parent identity and performs parent-column joins above the store.

## Generations and truthful reads

Every physical row carries `_write_gen`. A write may append a newer generation
before deleting the older one. Therefore:

- `read_one()` returns the highest generation for the requested identity;
- logical root reads deduplicate by identity;
- logical child reads deduplicate by parent identity plus child identity;
- a filtered read looks each matched row up again by its key, at most 1,000 keys
  in one `in` list, and drops a row whose newest generation no longer matches. A
  child lookup carries one list of parents and one of child identities;
- `max_write_gen()` is durable across process restarts.

A row written before `_write_gen` existed holds none. Treat a missing, null or
empty one as 0 everywhere: `max_write_gen()` returns 0 when no row holds one, and
a predicate on `_write_gen` compares it as 0, so `("_write_gen", "lt", 5)` finds
the row and the next write replaces it. In any other column a null matches no
comparison.

The conformance harness exercises overlapping generations and deletion. It does
not write unset generations; test those in your own suite.

## Updating matched rows

`Table.update()` and `Table.update_many()` make one call:

```python
def update_matched(self, table_name, identity_column, changes, new_columns) -> list: ...
```

`changes` maps each identity to that row's new column values. `new_columns` gives
the Arrow type of each named column the table lacks. `Table` has already refused
the identity and internal columns, and turned NumPy values into plain Python.

You don't have to write it. The `TableStore` default reads the stored rows, writes
them again at a new generation through your `write_rows()`, and removes the older
ones through your `delete_rows()`, with at most 1,000 identities in one `in` list.
Override it when your backend can change cells in place, and keep the contract:

- never insert. Return the identities that have no stored row, in input order;
- when you return any, nothing was written: no value and no new column;
- a column a row does not name keeps its value, also when another row names it.
  An explicit `None` clears it. `_row_fingerprint` stays as it was;
- start from each row's newest generation. A crash may have left an older one
  beside it, and every newest-generation read must show the change with the other
  columns of the newest row. You may keep `_write_gen` or raise it;
- check every value before you write the first one, so a refused value changes no row.

A subclass of `LanceDBStore` or `SqliteTableStore` that overrides `write_rows()` or
`delete_rows()` gets the default. A lock, a fence or a cache in those methods is
therefore never bypassed.

`LanceDBStore` reads the identities, their generations, and a changed column only
when some row leaves it out. LanceDB itself moves each matched row to a new data
file, its other columns included, so an updated row comes last in scan order.

## Schema evolution

`evolve_schema()` receives PyArrow data types. Adding an existing column must
be a no-op, including when a table currently contains zero rows. Return the
complete current column-name list.

Override `column_names()` when the backend can inspect its schema. Returning
`[]` is the base fallback.

Override `column_type()` too when the backend declares its column types. It returns
the PyArrow type of one stored column, also in a table without rows, and `None` for a
column it does not have. HyperTable asks it before it writes child rows, to refuse
`int` keys for a text identity column and the reverse. For a store that returns
`None`, HyperTable looks at one stored key, so a table without rows is not checked.

Projection is optional to push down. A store that accepts `columns=` on both
read methods advertises projection automatically. Otherwise HyperTable reads
full rows and uses `TableStore._project_rows()`. `rows(columns=...)` reaches
`read_rows()` with the identity and `_write_gen` added, and may filter on a
column it does not ask for. Raise `KeyError` for a requested column the table
does not have.

## Reserved storage

The store treats HyperTable's internal fields as ordinary physical values:

- `_row_fingerprint` and `_write_gen`;
- `_provenance_*` and `_recipe_fingerprint`;
- `_status` and `_error`;
- `_question`, the serialized waiting-question envelope;
- `_parent_id` on child grains;
- `_history_version`, and in an archive `_history_end` and `_history_removed`, on
  a table that [keeps history](#keeping-history).

These fields never cross the public row-read boundary. The table reconstructs
typed receipts, waiting rows, errors, and `PauseInfo` objects above the store.

## The helpers the shipped stores use

Import these from `hypergraph.materialization`; the modules behind them are private.

| Name | What it does |
|---|---|
| `python_type_to_arrow(tp)` | The PyArrow type a column of this Python type is stored as |
| `normalize_value(value)` | A stored NumPy or Arrow value as plain Python |
| `is_internal_column(name)` | Whether HyperTable owns the column, so a public row leaves it out |
| `RECIPE_COLUMN` | The column holding the recipe each row was derived with |
| `dedup_rows(rows, identity)` | The newest write of each root identity |
| `dedup_child_rows(rows, identity)` | The newest write of each parent and child identity |
| `build_lance_filter(where)` | A predicate as a LanceDB filter (needs the `materialization` extra) |

Both dedup helpers read a missing, null or empty `_write_gen` as 0, and keep the first
of two rows with the same generation:

```python
from hypergraph.materialization import dedup_rows

stored = [
    {"doc_id": "d-1", "title": "draft", "_write_gen": 1},
    {"doc_id": "d-1", "title": "final", "_write_gen": 2},
    {"doc_id": "d-2", "title": "other", "_write_gen": None},
]
assert [row["title"] for row in dedup_rows(stored, "doc_id")] == ["final", "other"]
```

## Optional capabilities

Implement `search()` for vector retrieval. Implement both `save_manifest()`
and `load_manifest()` to support persistent named indexes. If either manifest
method is missing, index creation fails loudly at use time.

### Keeping history

`history(root)` is the one method behind `as_table(..., keep_history=True)`. The
default returns `None`, this store keeps no history, and such a table is refused.
To support it, return a `TableHistory` for the root table and its child tables:

```python
class TableHistory(ABC):  # hypergraph.materialization._history, internal for now
    def open(self) -> None: ...
    def head(self) -> Head: ...                            # revision, version
    def reading(self) -> AbstractContextManager[None]: ...  # one committed state
    def commit(self, change: StagedChange) -> Head: ...
    def rows(self, table, as_of, where, *, limit=None, columns=None) -> list[dict]: ...
    def versions(self, table, where, *, since=0, limit=None, columns=None) -> list[dict]: ...
```

HyperTable never writes such a table through `write_rows()` or `delete_rows()`. It
derives a root row and its child rows, then hands all of it to one `commit()`:

- **Two counters for each root table.** `revision` moves on every commit and is
  written to `_write_gen`. `version` moves only when a public value or `_status`
  changed, and is written to `_history_version`. `row_effect()` tells which of the
  two a row change is; pass it both rows as your backend stores them.
- **Nothing between all and none.** One transaction holds the check, the new
  columns, every row and both counters. A commit that changes no row moves neither
  counter.
- **The check.** Raise `StaleRowError` when a commit after `change.seen` touched one
  of `change.parents`, in the root table or in any child table: a row added,
  changed, stamped again or removed. A removal must leave its revision behind, or a
  row that was deleted and inserted again goes unnoticed.
- **Removing a root row removes the child rows below it**, in every table the root
  ever had.
- **Refuse every other write.** `open()`, `write_rows()`, `delete_rows()`,
  `evolve_schema()`, `compare_and_set()` and `update_matched()` check inside their
  own transaction and raise `ValueError` for a table with history. This also stops a
  handle that was opened before the history was.

`SqliteTableStore` keeps the newest rows in `<table>`, every earlier version and
every removal in `<table>__history`, and the counters in `_history_roots`.

## Validate an implementation

```python
from hypergraph.materialization import check_store_conformance, validate_store

validate_store(MyStore(...))
check_store_conformance(MyStore(...))  # a fresh, empty store instance
```

The same conformance suite is run against `LanceDBStore`, `SqliteTableStore`
and an in-memory dict store. It covers schema opening and evolution,
predicates, projections, generations, matched updates, binary columns, and
child-table filtering. For a store whose `history()` returns one, it also covers
versions, `as_of` reads, whole versions under `limit`, stale commits, and the
refusal of other writes. It does not exercise `compare_and_set`, concurrent writers,
`search()`, or manifests; test those in your own suite.
