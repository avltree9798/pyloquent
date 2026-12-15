# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-15

### Added

- **Native Hoshiko support** (`pyloquent.hoshiko`). [Hoshiko](https://github.com/avltree9798/hoshiko) runs Cloudflare
  Workers-style Python applications on native CPython.
  - The `hoshiko` driver (`{"driver": "hoshiko", "binding": "DB"}`) works with a shared database binding through its
    D1-compatible API. The binding is looked up in `hoshiko.get_env()` on the first query, so opening the connection
    outside a Hoshiko process (a console command, for example) does not fail. Transactions are sent as one atomic batch,
    as with D1.
  - `manager_from_env()` builds a manager with one connection per database binding (`DB` is the default).
  - `object_manager(ctx)` (driver `hoshiko_object`) runs models on a Durable Object's own database (`ctx.sql`); nested
    `transaction()` blocks are savepoints inside the invocation's transaction.
  - `compile_migrations()` and `pyloquent hoshiko:migrations` compile migration classes into the numbered SQL files
    Hoshiko applies when a deployment activates. Compiled files keep their numbers and are never rewritten.

### Fixed

- **`Model.create()` on Cloudflare D1 set the primary key to 1 for every row.** The D1 binding driver's `execute()`
  returned the affected-row count for `INSERT`, which the query builder uses as the new row ID. It now returns the new
  row ID, as the SQLite driver does.

## [0.6.0] - 2026-12-12

### Security

- **Identifiers were interpolated into SQL without escaping the quote character.** Every grammar wrapped a column or table name as `"{name}"` (backticks on MySQL), so a name that reached the builder from input (a sort key, a filter field) could close the quote and inject SQL, e.g. `where('a" = 1 OR 1=1 --', 5)`. Delimiters inside an identifier are now doubled, so any input compiles to exactly one inert identifier. `table.*` is no longer quoted as a column literally named `*`.
- **Operators were interpolated into SQL, never bound.** `where`, `or_where`, `where_column`, joins, havings and relation constraints now validate the operator against an allow-list and raise `QueryException("Invalid operator: ...")` for anything else. **Behaviour change:** code that passed an unusual operator string must use one of the supported operators (comparison, `like`/`ilike`, `regexp`, bitwise, `is`/`is not`, `not` forms, `in`/`between`, `similar to`, and the PostgreSQL regex operators).

### Added

- **Local query scopes now work, as documented.** A `scope_<name>` method is callable on the model class and on any builder, so `Post.published().recent().get()` and `Post.where(...).published()` both work. A scope may be a plain function (called with the model class first, as in the documentation), a `classmethod` or a `staticmethod`; it may return the builder or mutate it and return `None`. See `pyloquent.orm.scopes`.
- **`Model.boot()`** is called once when each concrete model class is created, so global scopes and event listeners can be registered with `super().boot()` as the documentation shows.
- **`Model.add_global_scope()`, `Model.without_global_scope(name)` and `Model.without_global_scopes(names=None)`** at class level (previously only `SoftDeletes` had `add_global_scope`).
- **`pyloquent migrate:reset`**, the CLI command the documentation listed but which did not exist.
- **Factories can be used at class level**, as documented: `UserFactory.create()`, `UserFactory.create_many(5)`, `UserFactory.make()`, and custom states such as `PostFactory.draft().create()`. Instances keep working exactly as before.

### Fixed

- **A partial `select(...)` could corrupt data.** `Model.select("id", "name").first()` raised a `ValidationError` for any required field that was not selected; when it did hydrate, an unselected field with a default (`is_active: bool = True`) read back as that default, was reported dirty, and `save()` wrote the default over the real value. A partial row now validates only the columns it loaded, and dirty tracking, serialisation and `save()` touch only loaded or explicitly assigned fields. `first()` and `get()` now hydrate identically.
- **`Model.or_where(column, value)` (two-argument form) at class level** passed `value=None` explicitly and so lost the shorthand, treating the value as an operator.
- **Global scopes leaked into parent classes.** Registering a scope (STI discriminator, soft deletes, or `add_global_scope`) on a subclass mutated a dictionary shared with its parent. Scopes are now copy-on-write per class.
- **`MigrationRunner` rolled back by substring.** Rolling back `..._add_a` also matched `..._add_a_b.py` (same timestamp prefix), running its `down()` and reporting duplicates. Files are now matched on their exact name, and applied migrations are ordered by `id` instead of a one-second-resolution timestamp.
- `where_column` now has a precise type for its two-argument form (`mypy --strict` clean).

### Documentation

- `migrate:fresh` and `MigrationRunner.fresh()` are described accurately: they roll back every migration and run them again. Tables that were not created by a migration are left alone.

### Known limitations

- `QueryBuilder.insert_or_ignore()` returns `True` whether or not a row was inserted: the drivers do not report this consistently, so a reliable result needs a driver-level change.

## [0.5.2] - 2026-11-27

### Fixed

- **The D1 transaction buffer was shared across concurrent requests.** `D1BindingConnection` kept `_in_tx`/`_tx_stmts` on the connection instance. In a Cloudflare Worker isolate serving overlapping requests through one connection, a statement from request B could be buffered into request A's batch (committing or rolling back with A), and a second concurrent `transaction()` failed with "D1 does not support nested transactions". The buffer now lives in the base class's context-scoped `_active_transaction` ContextVar (as it already did for the PostgreSQL and MySQL connections), so each async context gets its own buffer and atomic `db.batch()`. `in_transaction()` is now correct for D1. `_in_tx` and `_tx_stmts` remain as read-only views of the current context's state. Regression tests run two interleaved transactions on one connection (one commits, one rolls back) and run a non-transactional statement concurrently with an open transaction.

### Added

- **`use_manager(manager)`**, exported from `pyloquent` and `pyloquent.database`: a context manager that scopes a `ConnectionManager` to the current async context. `get_manager()` (and therefore models and `SchemaBuilder`) prefers the scoped manager over the global one. Blocks nest, and the previous manager is restored on exit, including after exceptions. Use it instead of calling `set_manager()` per request in concurrent servers. The D1 Worker example in `DOCUMENTATION.md` now uses it.

## [0.5.1] - 2026-11-27

### Fixed

- **Nested `where` groups compiled to invalid SQL on every dialect.** `_compile_nested_where` returned the output of `_compile_wheres`, which already starts with `WHERE `, and the caller wrapped it in parentheses. Every callable group (`where(lambda q: ...)`, `or_where(lambda q: ...)`, and groups nested inside groups) therefore produced `... AND (WHERE "a" = ? OR "b" = ?)`, a syntax error. Condition compilation now lives in `_compile_where_conditions` (no keyword). `_compile_wheres` prepends `WHERE` once, and nested groups use the conditions directly. The previous test only checked that `(` appeared in the SQL. The new regression tests assert the exact SQL for single, `or_where` and doubly nested groups on SQLite, MySQL and PostgreSQL, and run a keyset-pagination query on a real in-memory SQLite database.
- **`D1BindingConnection.execute_many` escaped the surrounding transaction.** Inside `begin_transaction()` / `manager.transaction()`, `execute()` buffered its statement but `execute_many()` sent its own `db.batch()` straight away. A multi-row `QueryBuilder.insert([...])` therefore committed outside the atomic batch and survived a rollback. `execute_many` now buffers one statement per row while a transaction is open, so everything is flushed in the single commit batch or discarded on rollback. Outside a transaction it still sends one immediate native batch.
- `mypy --strict`: `_bind` splatted an `Optional[List]` (`Expected iterable as variadic argument`).

## [0.5.0] - 2026-07-31

This release improves the fidelity of model-based migration generation
(`make:migration --model`) and adds a declarative surface for the schema
constraints that Pydantic field types cannot express.

### Added

- **Declarative schema constraints on models.** New `pyloquent.schema.declarations` types — `ForeignKey`, `Index`, `Unique` (re-exported from `pyloquent` and `pyloquent.schema`) — can be listed on a model via `__foreign_keys__`, `__indexes__` and `__uniques__`. The create-migration generator emits the matching `table.foreign(...).references(...).on(...)`, `table.unique(...)` and `table.index(...)` calls. `ForeignKey(columns, references, on_delete=None, on_update=None, name=None)` supports single and composite keys; `references` accepts `"table.column"` and the composite `"table.(col_a, col_b)"` form. Foreign keys are **not** derived from relationship methods — they are declared explicitly.
- **`generate_create_migrations([...])`** generates create migrations for several models at once, topologically sorting tables so each table's foreign-key targets are created first. It raises `ValueError` on a foreign-key cycle (SQLite/D1 fold foreign keys into `CREATE TABLE` and cannot add them afterwards, so a cycle cannot be resolved automatically). Self-references and references to tables outside the set impose no ordering. `topological_sort_models([...])` is exposed for the ordering alone.
- Verified end-to-end against a real in-memory SQLite database (`tests/unit/test_migration_generator.py`): generated DDL enforces `NOT NULL`, the declared `VARCHAR(n)` type, a composite primary key (rejecting duplicates while allowing the same id under a different tenant), a composite foreign key (rejecting dangling references), and `ON DELETE CASCADE` — enforcement, not just text. Cross-dialect SQL shape is asserted for SQLite (inline FK), MySQL and PostgreSQL (`ALTER TABLE ... ADD CONSTRAINT`).

### Fixed

- **Required fields were generated as NULLable columns.** The generator computed non-nullability correctly but discarded it: `_column_line` only appended `.nullable()` (never its negation), and `Column.nullable` defaults to `True`, so a required field such as `name: str` produced `table.string("name")` — a NULLable column. Required (non-optional) fields now emit an explicit `table.string("name").nullable(False)`. Primary-key columns remain implicitly `NOT NULL` and carry no modifier.
- **Declared string lengths were ignored.** The generator read `field.annotation` but never `field.metadata`, so `Annotated[str, MaxLen(64)]`, `Field(max_length=64)` and `StringConstraints(max_length=64)` all generated `table.string("col")` (defaulting to `VARCHAR(255)`). The declared maximum is now honoured as `table.string("col", 64)`, including when nested inside `Optional[Annotated[...]]` (where Pydantic keeps the metadata on the annotation rather than on `field.metadata`).
- **`Optional[Annotated[T, ...]]` mis-resolved its column type.** Method resolution did not unwrap `Annotated`, so e.g. `Optional[Annotated[int, Gt(0)]]` fell back to `string` instead of `integer`. `Annotated` is now unwrapped before mapping the Python type to a Blueprint method.

### Changed

- **Generated `create` migration output changed for existing models** (regenerate to pick up the improvements): required columns now include `.nullable(False)`, and length-constrained string columns now include their declared length (e.g. `VARCHAR(64)` instead of `VARCHAR(255)`). Previously generated migration files are unaffected until regenerated.

### Notes

- The declarative constraints are consumed by the **create** generator only. `migrate:diff` continues to reconcile added/dropped **columns** only and does not manage foreign key, unique or index changes.

## [0.4.1] - 2026-07-31

### Fixed

- **`Blueprint.primary(...)` silently produced a non-unique index instead of a primary key — on every dialect.** `_compile_index` only honoured `Index.unique` and ignored `Index.primary`, so `table.primary("id")` / `table.primary(["a", "b"])` compiled to a plain `CREATE INDEX` (e.g. `CREATE INDEX "t_pkey" ON "t" ("id")`). The table had **no** primary key and duplicate rows were insertable with no error. Primary keys are now emitted inline as `PRIMARY KEY (...)` inside `CREATE TABLE` on all dialects (single-column and composite).
- **`Blueprint.foreign(...)` emitted invalid SQL on SQLite and Cloudflare D1.** Foreign keys fell through to the base `_compile_foreign_key`, which hard-codes `ALTER TABLE ... ADD CONSTRAINT ...` — a form SQLite does not support **at all** (it fails with `near "CONSTRAINT": syntax error`). Any migration declaring a foreign key aborted. This is the documented API (`DOCUMENTATION.md`, `SKILL.md`) failing on a documented target (D1). SQLite/D1 now fold the constraint into the `CREATE TABLE` body as an inline `FOREIGN KEY (...) REFERENCES ...` clause. Affects `sqlite`, `d1` and `d1_binding` (all three use `SQLiteGrammar`).

### Changed

- `Grammar.compile_create_table` now distinguishes table-level constraints that must live inside `CREATE TABLE (...)`. A new overridable hook `_create_table_foreign_keys_inline()` (returns `False` on the base, `True` on `SQLiteGrammar`) selects inline foreign keys for SQLite/D1 while MySQL/PostgreSQL keep the valid `ALTER TABLE ... ADD CONSTRAINT` form. Two helpers were extracted — `_compile_primary_key_clause()` (inline `PRIMARY KEY (...)`, all dialects) and `_compile_foreign_key_inline()` (the shared `FOREIGN KEY (...) REFERENCES ...` fragment, now also composed by the ALTER-based `_compile_foreign_key()`). No change to MySQL/PostgreSQL output.

### Notes

- Verified end-to-end against a real in-memory SQLite database (`tests/unit/test_grammar_create_table.py`): the generated DDL is accepted, the primary key rejects duplicate rows, dangling foreign keys are rejected, and `ON DELETE CASCADE` actually cascades — enforcement, not just text. For Cloudflare D1 this makes `ON DELETE CASCADE` (e.g. tenant/dependent-row purge) provable at the database rather than best-effort application `DELETE`s.

## [0.4.0] - 2026-07-31

This release pairs the pooled-driver transaction-atomicity fix with a
project-wide typing pass: the entire `pyloquent` package now type-checks clean
under `mypy --strict`, newly enforced in CI and pre-commit.

### Fixed

- **Transactions provided no atomicity on PostgreSQL and MySQL** — `Model.transaction()` / `ConnectionManager.transaction()` could silently leave partial writes committed after a mid-transaction failure. The pooled drivers acquired a *fresh* pooled connection per statement (`async with self._pool.acquire()`), so `begin_transaction` / `commit` / `rollback` ran against connections unrelated to the actual `INSERT`/`UPDATE`/`DELETE`s — nothing was ever rolled back as a unit. On MySQL this was worse: `BEGIN` was issued on a pooled connection that was then returned to the pool, leaking an open transaction onto a connection later handed to a different request. Transaction state was also a plain attribute on a `Connection` object shared across concurrent requests, so overlapping requests corrupted each other's state.

### Changed

- Transaction state is now scoped to the async context via `contextvars.ContextVar` on the base `Connection` (new `Connection.in_transaction()` helper). While a transaction is active, a single pooled connection is **pinned** for that context and every `execute` / `fetch_all` / `fetch_one` / `execute_many` on it routes to that connection, which is released back to the pool on `commit`/`rollback`. PostgreSQL uses a stack of asyncpg `Transaction` objects for native savepoint nesting; MySQL uses `conn.begin()` plus `SAVEPOINT` / `RELEASE SAVEPOINT` / `ROLLBACK TO SAVEPOINT` for nesting and suppresses its per-statement autocommit while a transaction is open. `commit` is strict (raises if no transaction is active); `rollback` is lenient (no-op) so a failed commit is never masked. Concurrent tasks are guaranteed never to share a pinned connection.
- **The whole `pyloquent` package is now `mypy --strict` clean** — 0 errors across all 66 source files (previously unchecked). This was a behaviour-preserving, type-only pass covering models, the metaclass, the query builder and expressions, all grammars, the schema builder, every relation class, collections, cache, migrations, factories, observers, the CLI and the pooled/D1 drivers. Key internal conventions established along the way: `Model.query` / `ModelMeta.query` resolve through a `TYPE_CHECKING`-only `QueryBuilder` import (removing the old shadowing classmethod); the `SoftDeletes` trait is modelled as a `Model` subclass under `TYPE_CHECKING`; and `_get_key_name()` is now a `@classmethod` returning `str`, used everywhere a single primary-key column name is needed (composite `__primary_key__` remains `ClassVar[Union[str, List[str]]]`). No runtime behaviour or emitted SQL changed.

### Added

- **`mypy --strict` is now enforced as a CI and pre-commit gate**, locking in the zero-error state above. A new `typecheck` job in `.github/workflows/test.yml` runs `mypy --strict --ignore-missing-imports -p pyloquent` against a pinned mypy `1.7.1`; the pre-commit `mypy` hook now runs over the whole package (`-p pyloquent`, `pass_filenames: false`) so local and CI results match exactly. `types-python-dateutil` was added to the `dev` extra.

### Notes

- Regression coverage added in `tests/unit/test_transactions_pooled.py` (10 tests) using in-process fake asyncpg/aiomysql pools, since neither driver is installed in CI. These cover connection pinning, all-or-nothing commit/rollback, savepoint nesting, cross-task isolation, and MySQL's no-per-statement-commit behaviour. Test suite now at **1181 passing**. The `mysql_connection.py` / `postgres_connection.py` drivers remain outside the coverage gate (they require live external services), consistent with the existing `omit` list.
- The typing pass is purely internal: no public signatures were removed or narrowed in a breaking way, and the 100% test-coverage gate is unchanged. `TYPE_CHECKING` import blocks added during the pass carry `# pragma: no cover`, matching the repository convention. Final state: **1181 passing, 5 skipped**, 100% coverage, 0 `mypy --strict` errors.

## [0.3.19] - 2026-06-30

### Fixed

- **`belongs_to_many` (and any `select_raw`) crashed on PostgreSQL** with `TypeError: argument of type 'RawExpression' is not iterable`. `PostgresGrammar` overrode `_compile_columns` solely to support `DISTINCT ON`, but in doing so duplicated the base column loop and dropped its `RawExpression` branch. Raw pivot selects (`BelongsToMany._create_query` emits `select_raw("<related>.*")` and `select_raw("<pivot>.<key> as pivot_<key>")`) therefore fell through to `_wrap_column(RawExpression)`, whose `"." in column` test raised. This broke **every** `belongs_to_many` read on PostgreSQL (not just seeding); the SQLite/MySQL test suite never caught it because those dialects use the base method.

### Changed

- Refactored the SELECT-keyword logic into `Grammar._compile_select_keyword`, overridden by `PostgresGrammar` for `DISTINCT ON`. The column-compilation loop (RawExpression / aliased dict / plain column) now lives in exactly one place (`Grammar._compile_columns`), so dialects can no longer drift out of sync. No SQL output changes for existing queries.

### Notes

- Reported by a downstream PostgreSQL app. Regression coverage added in `tests/unit/test_mysql_postgres_grammar.py` (raw select, the exact `belongs_to_many` pivot shape, and raw select combined with `DISTINCT ON`).

## [0.3.18] - 2026-06-30

### Fixed

Two "serialise non-primitive values for storage" bugs, both hit in production on Cloudflare D1 (Python Workers):

- **D1 rejected `datetime` (and other non-primitive) bind parameters** — the D1 binding driver passed values straight to `stmt.bind(*params)`, so Pyodide converted a Python `datetime` to a JS `Date` and D1 raised `D1_TYPE_ERROR: Type 'object' not supported for value 'Tue Jun 30 2026 …'`. This fired on the auto-managed `created_at` / `updated_at` timestamps of any model. Both D1 drivers now coerce bind parameters to D1-safe primitives via `pyloquent/d1/_coerce.py` (`datetime`/`date`/`time` → ISO string, `Decimal` → str, `UUID` → str, `Enum` → its value, `dict`/`list` → JSON). Applied at the single bind choke point (`D1BindingConnection._bind`) and in the HTTP client (`query` / `batch`). The conversion is **D1-specific** — asyncpg/aiosqlite keep native objects.
- **`json`-cast columns crashed on nested `datetime`/`Decimal`** — `json.dumps(value)` (in `Model._set_cast_attribute` and `JSONType.process_bind_param`) raised `Object of type datetime is not JSON serializable` when a JSON payload contained a datetime (e.g. a `meta = {"fetched_at": <datetime>}` column). Both now pass `default=str`. Regression coverage in `tests/integration/test_json_cast_save.py` and `tests/unit/test_d1_binding.py`.

### Notes

- D1 (SQLite) has no native JSON storage/bind type — JSON is stored as TEXT and bound as a string — so serialising via the `json` cast is the correct approach; D1 still supports SQLite's `json_extract` / `->` / `->>` for querying it.
- Reported by a downstream Cloudflare Python Workers app.
- Test count: **1174 passing** (+6 from 0.3.17); 100% coverage maintained (the `pyloquent/d1/*` layer is exercised by `tests/unit/test_d1_binding.py` but excluded from the coverage gate).

## [0.3.17] - 2026-06-17

### Fixed / Added

Completes the cross-dialect grammar audit — the remaining items from the 0.3.16 notes are now resolved:

- **`ilike` is now portable (Fixed)** — `where(col, 'ilike', x)` was emitted verbatim on every dialect, but only PostgreSQL has `ILIKE`; MySQL and SQLite raised a syntax error. A new `Grammar._compile_operator()` hook (driven by `supports_ilike()`) keeps native `ILIKE` on PostgreSQL and translates `ilike` / `not ilike` → `LIKE` / `NOT LIKE` (case-insensitive by default) on MySQL and SQLite. Applies to `WHERE` and `HAVING`.
- **`enum` via `.change()` on PostgreSQL (Fixed)** — `_compile_change_column` emitted `ALTER COLUMN ... TYPE VARCHAR(255) CHECK (...)`, which PostgreSQL rejects (a `CHECK` cannot live in a `TYPE` clause). It now changes the type to a plain `VARCHAR(255)` (with a `USING` cast) and adds the allowed-values constraint as a separate `ADD CONSTRAINT ... CHECK` statement.
- **Timezone-aware types on PostgreSQL (Fixed)** — `date_time_tz` / `timestamp_tz` / `time_tz` mapped to a plain `TIMESTAMP` / `TIME` (not timezone-aware). They now render `TIMESTAMP[(p)] WITH TIME ZONE` / `TIME[(p)] WITH TIME ZONE`.
- **Table `engine` / `charset` / `collation` / `comment` are now emitted (Added)** — previously stored on the Blueprint but silently dropped. MySQL emits them as table options (`ENGINE=… DEFAULT CHARACTER SET … COLLATE … COMMENT=…`); PostgreSQL emits a separate `COMMENT ON TABLE … IS …` statement (charset/collation are not table-level there); SQLite emits nothing. Wired via overridable `_compile_create_table_options()` / `_compile_post_create_statements()` hooks. String literals (comments) use the `''`-escaping `_quote_string` helper.

### Notes

- Cross-dialect grammar audit (0.3.12, 0.3.14–0.3.17) is now complete: boolean defaults, MySQL-only column types, enum/set, `UNSIGNED`, string-default escaping, `ilike`, tz types, and table options all behave correctly on SQLite / MySQL / PostgreSQL.
- Test count: **1168 passing** (+7 from 0.3.16); 100% coverage maintained.

## [0.3.16] - 2026-06-17

### Fixed

Two more cross-dialect DDL bugs found during a grammar audit (same root cause class — the MySQL-flavoured base grammar leaking into PostgreSQL):

- **`UNSIGNED` modifier produced invalid DDL on PostgreSQL** — `_compile_column` appended `UNSIGNED` for unsigned columns, which PostgreSQL has no concept of (`BIGINT UNSIGNED` is a syntax error). This commonly fired via `unsigned_big_integer(...)` foreign-key columns. The modifier is now produced by an overridable `_compile_unsigned()` hook, and `PostgresGrammar` drops it. MySQL keeps `UNSIGNED`; SQLite (which tolerates it via type affinity) is unchanged.
- **String column defaults were rendered with `repr()`** — a default containing an apostrophe (e.g. `default("O'Brien")`) produced `"O'Brien"`, a double-quoted *identifier* in standard SQL/PostgreSQL → error (it only worked on MySQL's default quoting mode). `_compile_default_value` now uses the `_quote_string` helper (single-quoted, `''`-escaped) for string defaults across all grammars. Normal defaults like `'active'` are unchanged.

Coverage in `tests/unit/test_grammar_schema.py` and `tests/unit/test_mysql_postgres_grammar.py` (PostgreSQL fix + MySQL guards).

### Notes

- Remaining audit observations (not yet addressed): `enum` via `.change()` on PostgreSQL (see 0.3.15), and the `ilike` operator passed to MySQL/SQLite is emitted verbatim (those engines reject it) — use `like` there.
- Test count: **1161 passing** (+4 from 0.3.15); 100% coverage maintained.

## [0.3.15] - 2026-06-17

### Fixed

- **`enum` / `set` columns produced invalid DDL on PostgreSQL and SQLite** — the base map emitted MySQL-style inline `ENUM('a','b')` / `SET('a','b')`, which only MySQL supports. PostgreSQL rejects them (`type "enum" does not exist`) and SQLite raises a syntax error (its type-name grammar allows only numeric arguments); SQLite had silently *appeared* to work elsewhere via type affinity, but enum/set genuinely failed there too. Both `PostgresGrammar` and `SQLiteGrammar` now render:
  - `enum` → `VARCHAR(255) CHECK ("col" IN ('a', 'b'))` (a portable, constraint-preserving form — the strategy Laravel uses for these drivers)
  - `set` → `TEXT` (PostgreSQL/SQLite have no SET type; the membership constraint is a MySQL-only guarantee)
  MySQL keeps native `ENUM(...)` / `SET(...)`. Allowed values are now quoted with a proper SQL string literal helper (`_quote_string`, `''`-escaped) instead of Python `repr()`, which could emit a double-quoted *identifier* for values containing an apostrophe. Coverage in `tests/unit/test_grammar_schema.py` (SQLite) and `tests/unit/test_mysql_postgres_grammar.py` (PostgreSQL CHECK + MySQL native guard).

### Notes

- Completes the cross-dialect column-type work begun in 0.3.14 (the remaining `enum`/`set` gap that release called out).
- Limitation: changing a column *to* an enum via `.change()` on PostgreSQL is not supported (a `CHECK` cannot be added inside `ALTER COLUMN ... TYPE`); use `schema.statement()` for that. `CREATE TABLE` — the common path — is fully fixed.
- Test count: **1157 passing** (+6 from 0.3.14); 100% coverage maintained.

## [0.3.14] - 2026-06-17

### Fixed

- **MySQL-only column types produced invalid DDL on PostgreSQL** — the base `_compile_column_type` map is MySQL-flavoured and `PostgresGrammar` inherited it wholesale, so several Blueprint types emitted type names PostgreSQL rejects with `type "..." does not exist`. The trigger was `table.long_text(...)` → `LONGTEXT` (SQLite silently accepted it via type affinity, masking the mismatch). `PostgresGrammar` now overrides `_compile_column_type` to remap the offenders to their PostgreSQL equivalents, applying to both `CREATE TABLE` and `ALTER TABLE ... TYPE` (`.change()`):
  - `long_text` / `medium_text` → `TEXT`
  - `tiny_integer` → `SMALLINT`, `medium_integer` → `INTEGER`
  - `double` → `DOUBLE PRECISION`
  - `binary` → `BYTEA`
  - `date_time` → `TIMESTAMP` (precision preserved)
  - `year` → `INTEGER`
  Valid types (`text`, `string`, `json`/`jsonb`, `uuid`, `boolean`, `timestamp`, …) are untouched, and SQLite/MySQL output is unchanged. Coverage in `tests/unit/test_mysql_postgres_grammar.py` (incl. a MySQL guard that `long_text` stays `LONGTEXT`).

### Notes

- Surfaced by a downstream migration using `table.long_text(...)` against PostgreSQL.
- Still **not** modelled for PostgreSQL: `enum` / `set` emit MySQL-style inline definitions (`ENUM(...)` / `SET(...)`) that PostgreSQL cannot create inline (they require a `CREATE TYPE` or `VARCHAR + CHECK`). Use `schema.statement()` (0.3.13) for those until a dedicated API lands.
- Test count: **1151 passing** (+6 from 0.3.13); 100% coverage maintained.

## [0.3.13] - 2026-06-17

### Added

- **`SchemaBuilder.statement(sql, bindings=None)`** — a raw-SQL escape hatch for migrations, mirroring Laravel's `DB::statement()`. The fluent Blueprint models tables/columns/indexes/foreign keys, but engine-specific DDL it does not cover — PostgreSQL **row-level security** (`ALTER TABLE … ENABLE ROW LEVEL SECURITY`, `CREATE POLICY …`), extensions, triggers, functions, materialised views — previously forced apps to reach into `get_manager().connection()` internals from inside a migration. `await schema.statement(...)` now runs raw DDL/DML on the migration's connection as a first-class, documented operation (optional positional `bindings` for parameterised SQL). Coverage in `tests/integration/test_schema_alter.py`.

### Notes

- Requested by a downstream app whose PostgreSQL RLS migrations had no supported expression path through the schema builder.
- Raw statements are passed through verbatim, so dialect-specific DDL only runs on that engine — guard it if your migrations target multiple databases.
- Test count: **1145 passing** (+2 from 0.3.12); 100% coverage maintained.

## [0.3.12] - 2026-06-17

### Fixed

- **Boolean column defaults produced invalid DDL on PostgreSQL** — the base grammar compiled a `bool` default to the integer literal `0` / `1`. SQLite and MySQL accept that, but PostgreSQL is strictly typed and rejects `DEFAULT 0` on a `BOOLEAN` column (`column "x" is of type boolean but default expression is of type integer`). `PostgresGrammar` now overrides `_compile_default_value` to render booleans as the `TRUE` / `FALSE` keywords, so `table.boolean('flag').default(False)` emits `DEFAULT FALSE` on PostgreSQL while SQLite/MySQL keep `DEFAULT 0`. Applies to both `CREATE TABLE` and `ALTER TABLE ... SET DEFAULT` (`.change()`). Coverage in `tests/unit/test_mysql_postgres_grammar.py` (incl. a MySQL guard that defaults stay `0` / `1`).

### Notes

- Surfaced running generated migrations against PostgreSQL where SQLite had silently accepted the integer literal. Boolean column defaults are now portable across all three engines — no need to strip them from migrations.
- Test count: **1143 passing** (+5 from 0.3.11); 100% coverage maintained.

## [0.3.11] - 2026-06-17

### Fixed

- **Auto-timestamps were not written back to the in-memory model on `save()`** — `_perform_insert` / `_perform_update` set `created_at` / `updated_at` in the database payload and in `self._original`, but never on the instance attributes. Two consequences:
  1. A freshly created or updated model serialised `created_at` / `updated_at` as `null` (the row had the values, the Python object did not).
  2. **Data loss:** because `self._original` held the real timestamp while the attribute stayed `None`, the *next* `save()` saw `created_at` as dirty and issued `UPDATE … SET created_at = NULL`, destroying the original creation time.
  Both insert and update paths now `setattr` the timestamps onto the instance, so the model reflects them immediately and `created_at` survives subsequent updates. Regression coverage in `tests/integration/test_model_timestamps.py` (asserts the **instance** attributes and round-trips an update — the previous tests only checked `self._original`, which is why the gap was missed).

### Notes

- Discovered while auditing serialised timestamps in a downstream GRC project.
- Test count: **1138 passing** (+4 from 0.3.10); 100% coverage maintained.

## [0.3.10] - 2026-06-17

### Fixed

- **`make:migration --model` emitted invalid Python for enum defaults** — the migration generator rendered a field's default via `repr()`. For a `str`/`int`-based enum (e.g. `class Status(str, Enum)`) `isinstance(value, str)` is `True`, but `repr(Status.ACTIVE)` is `"<Status.ACTIVE: 'active'>"` — not valid Python — so a generated line became `table.string("status").default(<Status.ACTIVE: 'active'>)`, which fails to import/compile. `_render_default` now unwraps `enum.Enum` members to their underlying `.value` first, producing `table.string("status").default('active')`. Regression coverage in `tests/unit/test_migration_generator.py`.

### Notes

- Discovered in the wild generating migrations for a downstream FastAPI/Pyloquent project whose models use `str`-based enums for status fields.
- Test count: **1134 passing** (+2 from 0.3.9); 100% coverage maintained.

## [0.3.9] - 2026-06-17

### Fixed

- **`__hidden__` fields leaked through FastAPI `response_model`** — Pyloquent only overrode the Python-level `Model.model_dump()` to strip `__hidden__` / honour `__visible__` / `__appends__`. FastAPI serialises responses with `TypeAdapter(Model).dump_python()`, which calls Pydantic's *core* (Rust) serialiser and bypasses that override entirely — so a column listed in `__hidden__` (e.g. `password`, `secret`) was still returned in the HTTP response. The same gap affected `model_dump_json()` and the recursive serialisation of nested/related models. The rules are now registered as a Pydantic `model_serializer` (`Model._pyloquent_serialise`), so they apply uniformly across `model_dump()`, `model_dump_json()`, nested serialisation, and FastAPI `response_model`. Regression coverage in `tests/unit/test_serialization_hidden.py` and `tests/integration/test_fastapi_response_model.py`.

### Notes

- The serialiser is intentionally left without a `-> Dict[str, Any]` return annotation: annotating it would collapse the model's JSON `serialization` schema to a bare object and erase the field list from a FastAPI `response_model` OpenAPI schema. The single-component `Model` schema (and its documented fields) is preserved.
- Discovered in the wild by a downstream FastAPI project.
- Test count: **1132 passing** (+12 from 0.3.8); 100% coverage maintained.

## [0.3.8] - 2026-06-14

### Added

- **Full table-alteration support in `Schema.table()`** — previously only `ADD COLUMN` worked and every drop/rename method was a silent no-op stub. The Blueprint now records alteration commands (modelled on Laravel's Blueprint) and the grammars compile them per dialect:
  - `drop_column(name | [names])`, `rename_column(from, to)`
  - `drop_index(name | [columns])`, `drop_unique(...)`, `drop_full_text(...)`, `drop_spatial_index(...)`, `rename_index(from, to)`
  - `drop_primary([name])`, `drop_foreign(name | [columns])`, `drop_constrained_foreign_id(column)`
  - Convenience drops: `drop_timestamps()`, `drop_soft_deletes()`, `drop_remember_token()` (previously broken — missing `self`), `drop_morphs(name)`
  - Adding indexes and foreign keys in alter mode (`compile_alter_table` previously ignored `blueprint.indexes` / `blueprint.foreign_keys`)
  - Column modification via `.change()` — `MODIFY COLUMN` on MySQL, `ALTER COLUMN TYPE/SET|DROP NOT NULL/SET DEFAULT` on PostgreSQL
  - **SQLite** emits native `ADD COLUMN` / `RENAME COLUMN` (3.25+) / `DROP COLUMN` (3.35+); dropping a primary/foreign key, renaming an index, or `.change()` raise a clear `NotImplementedError` (SQLite requires a table rebuild). Coverage in `tests/unit/test_grammar_alter.py` and `tests/integration/test_schema_alter.py`.

- **Generate migrations from models** (`pyloquent.migrations.generator`) — Pyloquent models carry typed Pydantic fields, so a create-table migration can be scaffolded from a model (something Eloquent cannot do). CLI: `pyloquent make:migration <name> --model app.models.User`. Field types map to Blueprint calls (`str→string`, `int→integer`, `datetime→timestamp`, `dict`/`list→json`, `UUID→uuid`, `Decimal→decimal`, …); `Optional[...]→.nullable()`, literal defaults `→.default(...)`, `created_at`/`updated_at`→`timestamps()`, soft-delete `deleted_at`→`soft_deletes()`; primary key honours `__primary_key__` / `__incrementing__` / `__key_type__`.

- **Schema diff migrations** — `pyloquent migrate:diff <name> --model app.models.User --config ...` introspects the live table and emits an alter migration that adds model columns missing from the database and drops database columns no longer on the model. Coverage in `tests/unit/test_migration_generator.py` and `tests/integration/test_cli_generate.py`.

### Notes

- The alter API names mirror Laravel's Blueprint for familiarity.
- Test count: **1120 passing, 4 skipped** (+39 from 0.3.7); 100% coverage maintained.

## [0.3.7] - 2026-06-14

### Fixed

- **`Model.create()` / `save()` crashed for non-incrementing string/UUID primary keys** — `_perform_insert` always force-assigned the database's integer `lastrowid` to the primary key, ignoring `__incrementing__`. A model with `__incrementing__ = False` and a caller-supplied string key (e.g. `id: str`) therefore had its key overwritten with an `int`, raising `pydantic_core.ValidationError: Input should be a valid string`. The insert path now honours `__incrementing__`: for non-incrementing single primary keys the row is inserted as-is and the caller's key is preserved. Regression coverage in `tests/integration/test_string_primary_key.py`.

### Notes

- Discovered in the wild by the downstream Ometsuke project.
- Test count: **1081 passing, 4 skipped** (+3 from 0.3.6); 100% coverage maintained.

## [0.3.6] - 2026-06-14

### Fixed

- **Fluent column modifiers crashed with `'bool' object is not callable`** — chaining such as `table.string("uid").unique()` or `table.string("name").nullable(False)` raised a `TypeError` because `Column` was a dataclass whose `nullable` / `unique` / `index` / etc. were plain attributes, not callable setters. `Column` now backs every modifier with a non-data descriptor: reading (`column.nullable`) still returns the stored value (so grammars keep using `if not column.nullable` and identity checks keep working), while calling (`column.nullable()`) sets the modifier and returns the column for chaining. Supported chainable modifiers: `nullable`, `unsigned`, `primary`, `auto_increment`, `unique`, `index`, `first`, `change`, `default`, `comment`, `after`, `charset`, `collation`, `virtual_as`, `stored_as`, `srid`.
  - Column-level `.unique()` / `.index()` now emit the matching `CREATE [UNIQUE] INDEX` statements from `compile_create_table`.
  - The `DEFAULT` clause skips unset value modifiers (which read back as a callable proxy).
  - Regression coverage in `tests/unit/test_blueprint_helpers.py`.

- **`pyloquent migrate` (and `migrate:rollback` / `migrate:status` / `migrate:fresh`) failed with `'SQLiteConnection' object has no attribute 'connection'`** — the CLI constructed `SchemaBuilder(connection)` with a raw connection, but `SchemaBuilder` resolves its connection through a `ConnectionManager` (`manager.connection()`). The `DatabaseCommand` base now builds and connects a `ConnectionManager` from the loaded config, passes it to `SchemaBuilder`, hands the runner the underlying connection, and registers the manager globally via `set_manager` so migrations referencing models resolve correctly. Integration coverage in `tests/integration/test_cli_migrate.py`.

### Notes

- Both fixes were discovered in the wild by the downstream Ometsuke project.
- Test count: **1078 passing, 4 skipped** (+17 from 0.3.5); 100% coverage maintained.

## [0.3.5] - 2026-05-12

### Tests

- Restore 100% coverage. The dialect-specific overrides introduced in
  0.3.4 (SQLite / Postgres / MySQL `_compile_auto_increment_column`)
  shadowed the base `Grammar` implementation, leaving 11 lines
  unreachable through the per-dialect test paths. Added
  `tests/unit/test_grammar_base_fallbacks.py` which exercises the
  base class directly via a minimal `Grammar` subclass:

  * the inline `PRIMARY KEY` branch for non-auto-increment primary
    columns (e.g. UUID PKs),
  * the MySQL-flavoured fallback for grammars that don't override
    `_compile_auto_increment_column`,
  * the bare `_compile_auto_increment()` keyword.

  Total: 1061 passing, 4 skipped (+5 from 0.3.4).

## [0.3.4] - 2026-05-12

### Fixed

- **`Blueprint.timestamps()` / `timestamps_tz()` / `soft_deletes()` / `soft_deletes_tz()` crashed with `'bool' object is not callable`** — the helpers called `.nullable()` on the freshly-returned `Column`, but `Column` is a dataclass whose `nullable` field is a plain bool, not a fluent setter. They now set the attribute directly. Regression coverage in `tests/unit/test_blueprint_helpers.py`.

- **SchemaBuilder emitted invalid DDL in every dialect for auto-incrementing primary keys**. `id()`, `increments()`, `big_increments()`, etc. all produced `BIGINT UNSIGNED NULL AUTOINCREMENT` — which SQLite, PostgreSQL, and MySQL all reject:
  - **SQLite** now emits `"id" INTEGER PRIMARY KEY AUTOINCREMENT` (the only valid ROWID-alias form).
  - **PostgreSQL** now emits `"id" BIGSERIAL PRIMARY KEY` (or `SERIAL` / `SMALLSERIAL` for `increments()` / `small_increments()`).
  - **MySQL** now emits `` `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY `` (note: `AUTO_INCREMENT` with underscore is the correct MySQL spelling; the SQLite-style `AUTOINCREMENT` keyword is no longer leaked across dialects).
  - Each dialect's grammar now overrides `_compile_auto_increment_column` independently. Inline `PRIMARY KEY` is also emitted for any column with `column.primary = True`.
  - Acid-test coverage in `tests/unit/test_grammar_create_table.py` (runs the generated SQLite DDL against an in-memory `sqlite3` and asserts auto-increment works).

- **`__casts__ = "json"` was asymmetric — it decoded on read but did not re-encode on `.save()`**. `Model._perform_insert` correctly went through `_get_attributes_for_save()` (which calls `_set_cast_attribute`), but `_perform_update` used `_get_dirty_attributes()` directly and shipped a Python `dict` / `list` straight to the driver, where it crashed with `Error binding parameter: type 'dict' is not supported`. The cast is now applied symmetrically. Regression coverage in `tests/integration/test_json_cast_save.py`.

### Added

- **`QueryBuilder.order_by_raw(sql, bindings=None)`** — for dialect-specific ORDER BY expressions the builder doesn't model natively (e.g. `NULLS FIRST`, `COALESCE(...)`, computed `CASE` ordering). Bindings are tracked in the existing `order` bucket and bubble up to the final binding list. Companion type `RawOrderClause` exported from `pyloquent.query.expression`. Coverage in `tests/unit/test_order_by_raw.py`.

### Notes

- All four fixes were discovered in the wild by the downstream Mado project (built on Pyloquent + FastAPI). The Mado tests pass against this release without per-table workarounds.
- Test count: **1056 passing, 4 skipped** (1034 → 1056, +22).

## [0.3.3] - 2026-04-08

### Fixed

- **`UserWarning: Field name "value" shadows an attribute in parent "Model"`** — `Model` and `QueryBuilder` exposed a classmethod / method named `value()` (a proxy for retrieving a single scalar column from the first result).  Any user model with a `value` field would trigger a Pydantic v2 `UserWarning` on class creation.  Renamed `value()` → `scalar()` on both `QueryBuilder` and `Model` to free `value` as a safe field name.  Update call sites: `Model.scalar(column)` / `qs.scalar(column)`.

## [0.3.2] - 2026-04-08

### Fixed

- **CI: optional-driver tests skipped when not installed** — tests that patch `asyncpg.create_pool` or `aiomysql.create_pool` now call `pytest.importorskip` so they are gracefully skipped (not failed) in environments where those optional drivers are absent.

## [0.3.1] - 2026-04-08

### Fixed

- **`MySQLConnection.fetch_all` / `fetch_one`** — `aiomysql` was only imported inside `connect()` but referenced as `aiomysql.DictCursor` in `fetch_all` and `fetch_one` without a local import, causing `NameError: name 'aiomysql' is not defined` on every MySQL query.  Both methods now import `aiomysql` locally before use.

### Added

- **Connection health checks** — all three driver connections (`SQLiteConnection`, `PostgresConnection`, `MySQLConnection`) now accept three new config keys:
  - `pool_pre_ping` *(bool, default `False`)* — executes `SELECT 1` before every query and transparently reconnects if the connection is stale.  Equivalent to SQLAlchemy's `pool_pre_ping`.
  - `pool_recycle` *(int seconds, default `None`)* — maximum connection age before recycling.  For SQLite this triggers a reconnect on the next query after the threshold; for asyncpg it is forwarded as `max_inactive_connection_lifetime`; for aiomysql it is forwarded as the native `pool_recycle` pool option.
  - `reconnect_on_error` *(bool, default `False`)* — if a query raises a driver-level exception *and* a subsequent `ping()` confirms the connection is dead, the driver disconnects, reconnects, and retries the original statement once before re-raising as `QueryException`.  SQL errors on a live connection (bad table name, constraint violation, etc.) do **not** trigger reconnect.
- **`Connection.ping()`** — base-class implementation that temporarily disables `pool_pre_ping` to avoid infinite recursion, then issues `SELECT 1` via `fetch_one`.  All three concrete drivers override this with a lighter, pool-native check.
- **`Connection.ensure_connected()`** — evaluates `pool_recycle` age and `pool_pre_ping` liveness, then calls `disconnect` + `connect` if a reconnect is needed.  Called automatically at the top of every `execute`, `fetch_all`, and `fetch_one` in `SQLiteConnection`.

## [0.3.0] - 2026-04-08

### Added

#### Query Builder — Advanced SQL
- **CTEs** (`with_cte`, `with_recursive_cte`) — attach named `WITH` and `WITH RECURSIVE` clauses to any query via a fluent callback or a `QueryBuilder` instance.
- **Window functions** (`select_window`) — add `ROW_NUMBER`, `RANK`, `DENSE_RANK`, `SUM`, `AVG`, and any other window function with `PARTITION BY`, `ORDER BY`, and `ROWS/RANGE` framing.
- **Full outer join** (`full_join`) — `FULL OUTER JOIN` support across all grammars.
- **Raw joins** (`join_raw`) — attach a verbatim JOIN fragment including custom `ON` conditions and bindings.
- **Subquery joins** (`join_sub`, `left_join_sub`) — join against an inline subquery with an alias; accepts a builder or callback.
- **Callback ON clauses** (`join_on`) — build complex multi-condition `ON` clauses with `j.on(…).or_on(…)` inside a callback.
- `JoinClause.on()` and `JoinClause.or_on()` fluent helpers for multi-condition joins.

#### Batch Insert
- `Connection.execute_many(sql, rows)` — base fallback implementation that loops `execute()`.
- `SQLiteConnection.execute_many` — native `aiosqlite.executemany` override for batch performance.
- `QueryBuilder.insert()` now automatically uses `execute_many` when inserting multiple rows.

#### Schema Reflection
- `SQLiteGrammar`: `compile_table_exists`, `compile_column_exists`, `compile_index_exists`, `compile_get_tables`, `compile_get_columns`, `compile_get_indexes`, `compile_get_foreign_keys`.
- `PostgresGrammar`: full `information_schema` + `pg_indexes` reflection.
- `MySQLGrammar`: full `information_schema` + `statistics` reflection.

#### Model Enhancements
- **Composite primary keys** — `__primary_key__` now accepts `List[str]`. `_get_key()`, `_perform_update()`, `_perform_insert()`, and `delete()` all handle composite keys correctly.
- **Single Table Inheritance** — declare `__discriminator__` (column name) and `__discriminator_value__` (value for this subclass) on any `Model` subclass. `ModelMeta` automatically registers a global scope so every query is scoped to the right rows.
- **TypeDecorator integration** — `__casts__` now accepts `TypeDecorator` instances, subclasses, or string aliases registered via `register_type()`. Built-in types: `JSONType`, `CommaSeparatedType`.

#### New ORM Modules
- `pyloquent.orm.hybrid_property.hybrid_property` — descriptor giving Python-property behaviour on instances and a configurable SQL expression at the class level via `.expression`.
- `pyloquent.orm.type_decorator` — `TypeDecorator`, `JSONType`, `CommaSeparatedType`, `register_type`, `get_type`.
- `pyloquent.orm.identity_map.IdentityMap` — lightweight per-session row cache. Attach to any query with `query.with_identity_map(imap)`. Async context manager `IdentityMap.session()` scopes and auto-clears the map.
- `pyloquent.sync` — `run_sync(coro)`, `@sync` decorator, `SyncConnectionManager`, `SyncQueryProxy` for use in synchronous contexts (scripts, notebooks, tests).

#### SQLite Driver
- `journal_mode` config key — set `'wal'` for WAL mode (recommended for concurrent reads).
- `foreign_keys` config key — disable FK enforcement when needed.

#### QueryBuilder
- `with_identity_map(imap)` — attach an `IdentityMap` to a query; instances are cached and deduped on hydration.
- `clone()` now also copies `_ctes`, `_identity_map`, `_eager_loads`, `_scopes`, `_removed_scopes`, and cache state.

#### Cloudflare D1 — Native Worker Binding
- `D1BindingConnection` — full `Connection` subclass that wraps a native D1 binding (`env.DB`) without any HTTP round-trips.
  - `execute()`, `fetch_all()`, `fetch_one()`, `insert_get_id()` — core statement methods.
  - `execute_many(sql, rows)` — sends all rows via `db.batch()` in a single atomic call.
  - `batch(queries)` — low-level multi-statement atomic execution (`[(sql, bindings), ...]`).
  - `exec(sql)` — DDL via `db.exec()` (no parameter binding).
  - `dump()` — full SQLite database export as `bytes`.
  - `begin_transaction()` / `commit()` / `rollback()` — transaction-via-batch accumulation (no `BEGIN`/`COMMIT` SQL).
  - `get_tables()`, `table_exists()`, `column_exists()`, `get_columns()`, `get_indexes()`, `get_foreign_keys()` — schema reflection helpers.
  - `table(name)` — `QueryBuilder` factory shortcut.
- `D1Statement` — Pythonic prepared-statement wrapper with `.bind()`, `.all()`, `.first()`, `.run()`.
- `ConnectionManager.from_binding(binding)` — one-liner factory that returns a ready-to-use `ConnectionManager` with no `await connect()` required.
- `'d1_binding'` driver registered in `ConnectionManager._create_connection()` for config-dict construction.
- `_to_python()` / `_await_js()` helpers handle both real Pyodide JS proxies and duck-typed Python mocks transparently.

### Changed
- Version bumped to **0.3.0**.
- `QueryBuilder.insert()` now routes through `execute_many` for multi-row lists (single-row inserts are unchanged).

## [0.1.0] - 2024-XX-XX

### Added
- Initial release of Pyloquent
- Query Builder with fluent API
  - WHERE clauses (basic, IN, BETWEEN, NULL, NOT)
  - JOIN support (INNER, LEFT, RIGHT, CROSS)
  - ORDER BY, GROUP BY, HAVING
  - LIMIT and OFFSET
  - Aggregate functions (COUNT, MAX, MIN, SUM, AVG)
  - Raw SQL support
- Grammar-based SQL compilation
  - SQLite grammar
  - PostgreSQL grammar
  - MySQL grammar
- Model base class
  - Pydantic integration for validation
  - CRUD operations (Create, Read, Update, Delete)
  - Mass assignment protection (fillable/guarded)
  - Hidden attributes for serialisation
  - Dirty tracking
  - Model metadata via metaclass
- Collection class
  - Filtering (where, where_in, filter, reject)
  - Sorting (sort_by, sort_by_desc)
  - Transformation (pluck, map, key_by)
  - Aggregates (sum, avg, max, min)
  - Chunking support
- Relationships
  - HasOne - one-to-one relationships
  - HasMany - one-to-many relationships
  - BelongsTo - inverse relationships
  - Eager loading with `load()` method
- Database connections
  - SQLite support via aiosqlite
  - PostgreSQL support via asyncpg
  - MySQL support via aiomysql
  - Connection pooling for PostgreSQL and MySQL
  - Transaction support
- Connection Manager
  - Multiple named connections
  - FastAPI lifespan integration
  - Async context manager support
- Comprehensive test suite
  - Unit tests for grammar compilation
  - Unit tests for query builder
  - Unit tests for collection
  - Integration tests for CRUD operations
  - Integration tests for relationships
- Documentation
  - README with usage examples
  - FastAPI integration example
  - Basic usage example

### Features

#### Query Builder Example
```python
users = await User.where('is_active', True) \
    .where_in('role', ['admin', 'moderator']) \
    .order_by('created_at', 'desc') \
    .limit(10) \
    .get()
```

#### Model Example
```python
class User(Model):
    __table__ = 'users'
    __fillable__ = ['name', 'email']
    
    id: Optional[int] = None
    name: str
    email: EmailStr
    
    def posts(self):
        return self.has_many(Post)
```

#### CRUD Operations
```python
# Create
user = await User.create({'name': 'John', 'email': 'john@example.com'})

# Read
user = await User.find(1)
users = await User.where('active', True).get()

# Update
user.name = 'Jane'
await user.save()

# Delete
await user.delete()
```

#### Relationships
```python
# Get related models
posts = await user.posts().get()
author = await post.author().get()

# Create through relationship
post = await user.posts().create({'title': 'New Post'})
```

### Technical Details

- **Architecture**: Grammar-based SQL compilation separates query building from execution
- **Async-First**: All database operations use async/await
- **Type Safety**: Full type hints and Pydantic validation
- **Testability**: SQL can be compiled and tested without database connection
- **Framework Integration**: Native FastAPI support with lifespan events

### Dependencies

- pydantic >= 2.0.0
- pydantic-core >= 2.0.0
- asyncpg >= 0.28.0 (PostgreSQL)
- aiomysql >= 0.2.0 (MySQL)
- aiosqlite >= 0.19.0 (SQLite)
- typing-extensions >= 4.0.0

[0.1.0]: https://github.com/pyloquent/pyloquent/releases/tag/v0.1.0
