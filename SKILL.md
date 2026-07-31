---
name: pyloquent
description: >
  Comprehensive reference for building async Python applications with the Pyloquent ORM
  (Eloquent-style Active Record on Pydantic v2). Use when defining models, writing queries,
  relationships, migrations/schema, collections, soft deletes, events/observers, caching,
  factories, single-table inheritance, composite keys, hybrid properties, identity maps,
  type decorators, or when running Pyloquent on SQLite/PostgreSQL/MySQL, Cloudflare D1
  (HTTP or Worker binding / Python Workers / Pyodide), FastAPI, or synchronous scripts.
  This file reflects the actual v0.3.x implementation and flags where the shipped docs
  diverge from behaviour.
---

# Pyloquent ORM

Pyloquent is an **async-first, Eloquent-inspired ORM** where models are **Pydantic v2**
`BaseModel` subclasses. It targets SQLite (`aiosqlite`), PostgreSQL (`asyncpg`), MySQL
(`aiomysql`), and Cloudflare D1 (HTTP + native Worker binding). Every DB method is
`async def`; pure computation is sync.

This document is the source of truth for the API. Where the repo's `README.md` /
`DOCUMENTATION.md` disagree with the code, this file follows the code — see
[§16 Gotchas & doc corrections](#16-gotchas--doc-corrections).

---

## 0. Critical rules (read first)

1. **`set_manager()` is mandatory.** Models resolve their connection from a *global*
   `ConnectionManager`. Build a manager, then `set_manager(manager)` before touching any
   model. Without it, models fall back to a connection-less SQLite grammar (SQL compiles
   but cannot execute).
2. **Relationships are methods, called with `()`.** Define `def posts(self): return self.has_many(Post)`,
   then `await user.posts().get()`. `user.posts` is the *bound method*, not the data.
3. **Eager-loaded relations are read with `get_relation()`.** After `with_(...)` or
   `await user.load('posts')`, access via `user.get_relation('posts')` — **not** `user.posts`.
4. **No `Model.boot()` and no local `scope_*` methods exist.** Scopes are *global scopes only*
   (see [§4.13](#413-global-scopes)). The `boot()` / `scope_published()` patterns shown in
   `DOCUMENTATION.md` are not implemented.
5. **PostgreSQL/MySQL config key is `user`, not `username`.**
6. **`with_()` accepts only string relation names** (varargs). Constrained eager loads
   (`with_({'posts': lambda q: ...})`) are **not** supported.
7. **Collection has no `.all()` or `.to_dict_list()`.** Use `.to_array()` (list of dicts),
   `.to_json()`, `list(col)`, or `col.data`.
8. **`update()` / `delete()` on the builder require a WHERE clause** or they raise. Use
   `update_all()` / `delete_all()` / `truncate()` for unrestricted operations.
9. **Access `model_fields` via `self.__class__.model_fields`** (Pydantic v2 deprecation).
10. Import everything public from the top-level package: `from pyloquent import ...`.

---

## 1. Setup & connections

### 1.1 Drivers and config keys

`manager.add_connection(name, config: dict, default=False)`. The `driver` key selects the
connection class (default `"sqlite"`).

| Driver | `driver` value | Config keys (with defaults) |
|--------|----------------|------------------------------|
| SQLite | `sqlite` | `database=':memory:'`, `timeout=5.0`, `isolation_level=None`, `journal_mode=None` (e.g. `'wal'`), `foreign_keys=True` |
| PostgreSQL | `postgres` / `postgresql` | `host='localhost'`, `port=5432`, `database='postgres'`, `user='postgres'`, `password=''`, `ssl=None`, `min_size=1`, `max_size=10` |
| MySQL | `mysql` | `host='localhost'`, `port=3306`, `database=''`, `user='root'`, `password=''`, `charset='utf8mb4'`, `autocommit=False`, `min_size=1`, `max_size=10` |
| D1 (HTTP) | `d1` | `api_token`, `account_id`, `database_id`, optional `base_url` — **or** `binding` |
| D1 (Worker binding) | `d1_binding` | `binding` (**required**, e.g. `env.DB`) |

**Common resilience keys (all drivers):** `pool_pre_ping=False` (SELECT 1 before each query,
reconnect if stale), `pool_recycle=None` (max connection age in seconds),
`reconnect_on_error=False` (one disconnect/reconnect+retry on query error).

### 1.2 Bootstrapping

```python
from pyloquent import ConnectionManager
from pyloquent.database.manager import set_manager

manager = ConnectionManager()
manager.add_connection('default', {'driver': 'sqlite', 'database': 'app.db'}, default=True)
manager.add_connection('analytics', {
    'driver': 'postgres', 'host': 'localhost', 'port': 5432,
    'database': 'analytics', 'user': 'postgres', 'password': 'secret',
})  # models opt in with __connection__ = 'analytics'

set_manager(manager)          # REQUIRED — makes the manager global
await manager.connect()       # connect the default (or manager.connect('analytics'))
# ... use models ...
await manager.disconnect()    # connect_all() / disconnect_all() are aliases
```

`get_manager()` returns the global manager (lazily creating one). `manager.table('users')`
returns a raw `QueryBuilder` bound to a connection for table-level queries without a model.

### 1.3 Transactions

```python
# Context manager (recommended) — commits on success, rolls back on exception
async with manager.transaction():                 # or manager.transaction('analytics')
    user = await User.create({'name': 'John'})
    await Post.create({'user_id': user.id, 'title': 'Hello'})

# Manual
conn = manager.connection()                        # or connection('analytics')
await conn.begin_transaction()
try:
    ...
    await conn.commit()
except Exception:
    await conn.rollback()
    raise
```

The manager is also an async context manager: `async with ConnectionManager() as m: ...`
connects/disconnects automatically. `manager.lifespan()` returns the manager (FastAPI helper).

### 1.4 Synchronous usage (scripts / notebooks / CLI)

```python
from pyloquent.sync import run_sync, sync, SyncConnectionManager

user  = run_sync(User.find(1))                     # run any coroutine to completion
users = run_sync(User.where('active', True).get())

@sync                                              # wrap an async fn into a blocking one
async def get_users():
    return await User.all()
users = get_users()                                # no await

with SyncConnectionManager({'default': {'driver': 'sqlite', 'database': 'app.db'}}) as mgr:
    rows  = mgr.table('users').where('active', True).get()   # SyncQueryProxy
    count = mgr.table('users').count()
```

`SyncQueryProxy` auto-wraps chaining and runs coroutine terminals via `run_sync`. Explicit
sync terminals: `get`, `first`, `find`, `insert`, `update`, `delete`, `count`, `exists`, `pluck`.
`run_sync` is safe inside an already-running loop (it offloads to a worker thread).

---

## 2. Defining models

```python
from typing import Optional
from datetime import datetime
from pyloquent import Model

class User(Model):
    __table__    = 'users'                 # inferred (snake_case + pluralised) if omitted
    __fillable__ = ['name', 'email', 'age']

    id: Optional[int] = None
    name: str
    email: str
    age: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
```

### 2.1 Configuration attributes (class-level `ClassVar`)

| Attribute | Default | Purpose |
|-----------|---------|---------|
| `__table__` | `None` → inferred | Table name. STI subclasses inherit parent's table. |
| `__fillable__` | `[]` | Whitelist for mass assignment. If non-empty, only these fill. |
| `__guarded__` | `['id']` | Blacklist (used only when `__fillable__` is empty). |
| `__hidden__` | `[]` | Columns stripped from serialisation (all Pydantic paths). |
| `__visible__` | `[]` | If set, **only** these serialise (overrides hidden). |
| `__appends__` | `[]` | Computed accessors added to serialised output. |
| `__casts__` | `{}` | Per-column cast map (see [§2.2](#22-casting)). |
| `__timestamps__` | `True` | Auto-manage `created_at` / `updated_at`. |
| `__connection__` | `None` | Named connection from the global manager. |
| `__primary_key__` | `'id'` | PK column, or **list** for a composite key. |
| `__incrementing__` | `True` | DB auto-increment vs caller-supplied key. |
| `__key_type__` | `'int'` | Declared PK type. |
| `__with__` | `[]` | Relations always eager-loaded. |
| `__per_page__` | `15` | Default page size for pagination. |
| `__discriminator__` | `None` | STI discriminator column ([§10.1](#101-single-table-inheritance-sti)). |
| `__discriminator_value__` | `None` | STI value for this subclass. |
| `__foreign_keys__` | `[]` | Declared FKs the migration generator emits ([§11.6](#116-model-based-generation)). |
| `__indexes__` | `[]` | Declared (non-unique) indexes for the migration generator. |
| `__uniques__` | `[]` | Declared unique constraints for the migration generator. |

SoftDeletes adds `__soft_deletes__=True` and `__deleted_at_column__='deleted_at'` ([§9](#9-soft-deletes)).

Pydantic config in use: `populate_by_name=True`, `arbitrary_types_allowed=True`,
`from_attributes=True`, `validate_assignment=True`.

### 2.2 Casting

`__casts__` maps a column to a cast name. Casts apply symmetrically — decoded on hydrate,
encoded on save.

```python
class User(Model):
    __casts__ = {
        'age': 'int', 'balance': 'decimal:2', 'is_active': 'bool',
        'metadata': 'json', 'birth_date': 'date', 'last_login': 'datetime',
        'tags': 'comma_separated',
    }
```

Built-in cast names: `int`, `float`, `bool`, `string`, `json`, `date`, `datetime`,
`decimal:N`, `comma_separated`. A registered `TypeDecorator` name (or instance) is also
accepted and is checked **before** the built-in names ([§10.4](#104-custom-type-decorators)).
`datetime` parses ISO strings (handling a trailing `Z`); no-ops on `None`.

### 2.3 Accessors & appends

An appended attribute resolves to a method named `get_<attr>_attribute` **or** a `property`
of that name:

```python
class User(Model):
    __appends__ = ['full_name']
    first_name: str
    last_name: str

    def get_full_name_attribute(self):
        return f'{self.first_name} {self.last_name}'
    # or:  @property\n def full_name(self): ...

user.to_dict()          # includes 'full_name'
user.append('nickname') # per-instance append
```

### 2.4 Hidden / visible serialisation

Hidden/visible/appends are enforced by a registered Pydantic `model_serializer` (wrap mode),
so they apply to `to_dict()`, `model_dump()`, `model_dump_json()`, nested serialisation, and
**FastAPI `response_model`** — a `__hidden__` field never leaks.

```python
user.make_visible('password')   # per-instance un-hide
user.make_hidden('email')       # per-instance hide
user.to_dict(); user.to_array(); user.json()
```

---

## 3. CRUD

```python
# Create
user = User(name='John', email='j@x.com'); await user.save()
user = await User.create({'name': 'John', 'email': 'j@x.com'})

# Read
users = await User.all()                              # Collection
user  = await User.find(1)                            # None if missing
user  = await User.find_or_fail(1)                    # raises ModelNotFoundException
users = await User.find_many([1, 2, 3])               # Collection
user  = await User.where('email', 'a@x.com').first()
user  = await User.first_or_fail()
user  = await User.first_or_new({'email': 'n@x.com'}, {'name': 'N'})     # unsaved
user  = await User.first_or_create({'email': 'a@x.com'}, {'name': 'A'})  # saved
user  = await User.update_or_create({'email': 'a@x.com'}, {'name': 'A2'})

# Update
user.name = 'Jane'; await user.save()                 # saves dirty attributes
await user.update({'name': 'Jane', 'age': 31})        # fill + save
await User.where('active', False).update({'status': 'inactive'})   # mass update

# Delete
await user.delete()
await User.where('active', False).delete()
await User.destroy(1, 2, 3)                            # by PK(s) → count
await User.query.truncate()                            # all rows

# Instance extras
await user.refresh()                                  # reload from DB, clears relations
await user.touch()                                    # bump updated_at
await user.increment('login_count')                   # atomic; also updates in-memory
await user.decrement('credits', 5, extra={'last': 'buy'})
replica = await user.replicate({'email': 'copy@x.com'})   # unsaved copy without PK
await user.push()                                     # save self + cascade loaded relations
user.fill({...}); user.force_fill({...})              # mass assign (guarded / bypass)
```

Mass-assignment of a guarded/non-fillable key raises `MassAssignmentException`.

---

## 4. Query builder

Get a fresh builder via `Model.query` (a property — new instance each access) or classmethod
proxies (`User.where(...)`). All synchronous methods are chainable (mutate + return self);
`async` methods are terminal. `clone()` deep-copies builder state.

### 4.1 FROM / SELECT

```python
User.query.from_('users')          # .table('users') is an alias
User.select('name', 'email')       # replaces select list
User.query.add_select('created_at')
User.select_raw('COUNT(*) AS total, status', bindings=None)
User.distinct().select('country')  # distinct(*cols) → DISTINCT ON (Postgres)
```

### 4.2 WHERE family

```python
User.where('age', 18)                       # implicit '='
User.where('age', '>=', 18).where('active', True)
User.where('name', 'like', 'Ali%')
User.where('name', 'ilike', '%ali%')        # portable case-insensitive
User.where('deleted_at', None)              # None → IS NULL
User.where({'active': True, 'role': 'admin'})           # dict of ANDs
User.where(lambda q: q.where('a', 1).or_where('b', 2))  # nested group
User.or_where('vip', True)
User.where_not('status', 'x')
User.where_in('id', [1,2,3]); User.where_not_in('status', ['banned'])
User.or_where_in('id', [4,5]); User.or_where_not_in('id', [6])
User.where_between('age', (18, 65)); User.where_not_between('score', (0, 10))
User.where_null('deleted_at'); User.where_not_null('email_verified_at')
User.or_where_null('x'); User.or_where_not_null('y')
User.where_raw('LOWER(email) = ?', ['a@x.com']); User.or_where_raw('...', [...])
User.where_column('updated_at', '>', 'created_at')
```

**Subqueries** (callback receives a fresh builder; use `where_raw` to correlate):

```python
users = await User.where_exists(
    lambda q: q.from_('posts').where_raw('"posts"."user_id" = "users"."id"')
).get()
users = await User.where_not_exists(lambda q: q.from_('orders').where_raw('...')).get()
```

### 4.3 Joins

```python
User.join('posts', 'users.id', '=', 'posts.user_id')            # inner
User.left_join(...); User.right_join(...); User.full_join(...)  # same shape
User.cross_join('categories')
User.query.join_raw('LEFT JOIN audit_log al ON al.user_id = users.id AND al.active = ?', [1])

# Subquery join (builder or callback)
User.query.join_sub(
    lambda q: q.from_('orders').select('user_id').where('status', 'paid'),
    alias='paid', first='users.id', operator='=', second='paid.user_id')
User.query.left_join_sub(sub, alias='o', first='users.id', operator='=', second='o.user_id')

# Multi-condition ON via callback (JoinClause: .on / .or_on)
User.query.join_on('orders', lambda j:
    j.on('orders.user_id', '=', 'users.id').or_on('orders.alt_id', '=', 'users.id'))
```

### 4.4 Ordering / grouping / limits

```python
User.order_by('name'); User.order_by('created_at', 'desc'); User.query.order_by_desc('name')
User.query.order_by_raw('RANDOM()')                # or 'NULLS FIRST', CASE, etc.
User.latest(); User.latest('updated_at'); User.oldest()          # default 'created_at'
User.query.reorder('name', 'asc')                  # clear orders then add
User.group_by('status').having('total', '>', 5)    # .or_having(...)
User.limit(10); User.query.offset(20); User.query.for_page(3, 15)
User.query.take(10); User.query.skip(20)           # aliases of limit/offset
```

### 4.5 Aggregates (async, terminal)

```python
await User.count(); await User.where('active', True).count('id')
await User.max('age'); await User.min('age'); await User.sum('points'); await User.avg('age')
```

### 4.6 Terminal retrieval (async)

```python
await User.query.get()            # Collection[T]
await User.query.first()          # T | None
await User.query.first_or_fail()  # T | raises
await User.find(1); await User.find_or_fail(1); await User.find_many([1,2])
await User.query.pluck('email')   # List — single column
await User.query.scalar('name')   # first row's column value
await User.query.exists(); await User.query.doesnt_exist()
```

### 4.7 Insert / update / delete / upsert (async)

```python
await User.query.insert({'name': 'A', 'email': 'a@x.com'})        # single
await User.query.insert([{...}, {...}, {...}])                    # batch → native executemany
new_id = await User.query.insert_get_id({'name': 'A'}, sequence='id')

await User.where('active', True).update({'status': 'ok'})         # needs WHERE
await User.query.update_all({'status': 'ok'})                     # no WHERE
await User.where('id', 1).delete()                                # needs WHERE
await User.query.delete_all()                                     # no WHERE

await User.where('active', True).increment('score', 10, extra={'seen': True})
await User.where('level', 1).decrement('health', 5)

await User.query.insert_or_ignore([{'email': 'dup@x.com', 'name': 'D'}])   # skip conflicts
await User.query.upsert(
    [{'email': 'a@x.com', 'name': 'A', 'score': 100}],
    unique_by=['email'], update_columns=['name', 'score'])
await User.query.update_or_insert({'email': 'a@x.com'}, {'name': 'A'})
```

### 4.8 Pagination

```python
page = await User.paginate(per_page=15, page=2)
# {'data': [...], 'total', 'per_page', 'current_page', 'last_page', 'from', 'to'}
page = await User.simple_paginate(per_page=15, page=2)  # no COUNT; adds 'has_more'
# Model.paginate/simple_paginate default per_page to __per_page__
```

### 4.9 Chunking & streaming (async iterators)

```python
async for chunk in User.query.chunk(100): ...              # offset paging, list of models
async for chunk in User.query.chunk_by_id(100, 'id'): ...  # keyset paging
async for user in User.query.cursor(): ...                 # batches of 100, one at a time
async for user in User.query.lazy(1000): ...               # lazy per-item in chunks
await User.query.each(callback, chunk_size=1000)           # awaits coroutine callbacks
```

### 4.10 CTEs & window functions

```python
# WITH (non-recursive)
await Order.query.with_cte('recent', lambda q: q.from_('orders').where('status','open'))\
    .from_('recent').order_by('created_at', 'desc').get()

# WITH RECURSIVE (base UNION [ALL] recursive)
from pyloquent import QueryBuilder
await QueryBuilder(grammar, conn).with_recursive_cte(
    'tree',
    lambda q: q.from_('categories').where('parent_id', None),
    lambda q: q.from_('categories').join('tree', 'tree.id', '=', 'categories.parent_id'),
    union_all=True,
).from_('tree').get()

# Window functions
from pyloquent import WindowFrame
await Sale.query.select('region', 'amount')\
    .select_window('RANK', partition_by=['region'], order_by=['amount DESC'], alias='rnk').get()

frame = WindowFrame(mode='ROWS', start='UNBOUNDED PRECEDING', end='CURRENT ROW')
await Order.query.select('total')\
    .select_window('SUM', 'total', order_by=['created_at'], frame=frame, alias='running').get()
# Any function name: ROW_NUMBER, RANK, DENSE_RANK, NTILE, LAG, LEAD,
# FIRST_VALUE, LAST_VALUE, SUM, AVG, COUNT, MIN, MAX
```

### 4.11 Row locking

```python
await User.where('id', 1).lock_for_update().first()   # SELECT ... FOR UPDATE
await User.where('id', 1).for_share().first()         # SELECT ... FOR SHARE
# No-op on SQLite; honoured on PostgreSQL/MySQL.
```

### 4.12 Conditional clauses & tap

```python
await User.query \
    .when(search, lambda q: q.where('name', 'like', f'%{search}%')) \
    .unless(include_inactive, lambda q: q.where('active', True)) \
    .tap(lambda q: logger.debug(q.to_raw_sql())) \
    .get()
# when/unless accept an optional default callback: when(cond, cb, default=cb2)
```

### 4.13 Global scopes

There are **no local scopes** and **no `boot()`**. Global scopes are named callbacks applied
by `Model.query` on every build.

```python
# Per-query add/remove
User.query.with_global_scope('active', lambda q: q.where('active', True))
User.query.without_global_scope('active')
User.query.without_global_scopes(['active', 'verified'])

# Register a permanent global scope on a model class (populate the dict the metaclass reads):
User._global_scopes = getattr(User, '_global_scopes', {})
User._global_scopes['active'] = lambda q: q.where('active', True)
```

SoftDeletes registers the `"soft_deletes"` scope and exposes the classmethod
`add_global_scope(name, callback)`; STI auto-registers an `sti_<col>` scope.

### 4.14 Query caching

```python
from pyloquent import CacheManager, MemoryStore, FileStore, RedisStore
CacheManager.store(MemoryStore())                       # or FileStore('/var/cache'), RedisStore(...)

await User.cache(3600).get()                            # TTL seconds
await User.cache_forever().get()
await User.cache(3600, 'active_users').where('active', True).get()   # explicit key
await User.query.cache(3600).cache_tags('users', 'active').get()
```

Caching only activates when a store is configured via `CacheManager.store(...)`; the cache
key defaults to an MD5 of the compiled SQL + bindings. `CacheManager` also has
`remember(key, seconds, cb)`, `remember_forever`, `sear`, `get/put/forget/flush/has`, and
`tags(*tags)`.

### 4.15 Debugging

```python
sql, bindings = User.where('active', True).to_sql()     # ('... WHERE "active" = ?', [True])
raw = User.where('active', True).to_raw_sql()           # inlined values — DEBUG ONLY
```

---

## 5. Relationships

Define relationships as **methods** returning a relation object. Call the method, then a
terminal (`get`, `first`, `get_results`, `count`, ...).

### 5.1 Model relationship helpers

| Helper | Signature (defaults inferred where `None`) |
|--------|--------------------------------------------|
| `has_one` | `has_one(related, foreign_key=None, local_key=None)` |
| `has_many` | `has_many(related, foreign_key=None, local_key=None)` |
| `belongs_to` | `belongs_to(related, foreign_key=None, owner_key=None)` |
| `belongs_to_many` | `belongs_to_many(related, table=None, foreign_key=None, related_key=None)` |
| `has_one_through` | `has_one_through(related, through, first_key=None, second_key=None, local_key=None, second_local_key=None)` |
| `has_many_through` | `has_many_through(related, through, first_key=None, second_key=None, local_key=None, second_local_key=None)` |
| `morph_one` | `morph_one(related, name, type_column=None, id_column=None, local_key=None)` |
| `morph_many` | `morph_many(related, name, type_column=None, id_column=None, local_key=None)` |
| `morph_to` | `morph_to(name, type_column=None, id_column=None, owner_key=None)` (no `related`) |
| `morph_to_many` | `morph_to_many(related, name, table=None, foreign_pivot_key=None, related_pivot_key=None, parent_key=None, related_key=None)` |
| `morphed_by_many` | `morphed_by_many(related, name, table=None, foreign_pivot_key=None, related_pivot_key=None, parent_key=None, related_key=None)` |

Defaults: foreign key = snake_case class name + `_id`; local/owner key = `__primary_key__`.
`belongs_to_many` builds an alphabetical pivot name (`role_user`) when `table` is omitted.
Morph defaults: `type_column=f'{name}_type'`, `id_column=f'{name}_id'`.

```python
class User(Model):
    def phone(self):   return self.has_one(Phone)
    def posts(self):   return self.has_many(Post)
    def roles(self):   return self.belongs_to_many(Role)

class Post(Model):
    def author(self):  return self.belongs_to(User, foreign_key='author_id')
    def comments(self): return self.morph_many(Comment, 'commentable')
    def tags(self):    return self.morph_to_many(Tag, 'taggable')

class Comment(Model):
    def commentable(self): return self.morph_to('commentable')

class Tag(Model):
    def posts(self):   return self.morphed_by_many(Post, 'taggable')

class Country(Model):
    def posts(self):   return self.has_many_through(Post, User)
    def profile(self): return self.has_one_through(Profile, User)
```

### 5.2 Common relation methods (all types)

Inherited from the base `Relation`: `get()`, `first()`, `count()`, `where(col, op=None, val)`,
`order_by(col, dir='asc')`, `limit(n)`, `chunk(count)` (async gen), `query` (property),
`__call__()`. Chain builder methods then a terminal:

```python
posts = await user.posts().where('published', True).order_by('created_at', 'desc').get()
one   = await user.phone().first()
n     = await user.posts().count()
```

### 5.3 Type-specific relation methods

| Method | Available on |
|--------|--------------|
| `get_results()` | all (returns model / `Collection` per arity) |
| `create(attrs)` | HasOne, HasMany, MorphOne, MorphMany, HasManyThrough |
| `save(model)` | HasOne, HasMany, MorphOne, MorphMany |
| `save_many(models)` / `create_many(list)` | HasMany, MorphMany |
| `find(id)` / `find_many(ids)` | HasMany, MorphMany, BelongsToMany |
| `update(attrs)` / `delete()` | HasOne, HasMany, MorphOne, MorphMany |
| `associate(model)` / `dissociate()` | BelongsTo (**async**), MorphTo (**sync**) |
| `get_related_type()` / `get_related_id()` | MorphTo |

```python
post = await user.posts().create({'title': 'Hello'})
await user.posts().save(existing_post)
await user.posts().save_many(Collection([p1, p2]))
found = await user.posts().find(post_id)

await comment.commentable().first()                # resolves to Post or Video
await post.author().associate(user); await post.save()   # BelongsTo (await)
```

### 5.4 Pivot methods (many-to-many)

| Method | BelongsToMany | MorphToMany | MorphedByMany |
|--------|:---:|:---:|:---:|
| `attach(ids, attributes=None)` | ✅ | ✅ | ✅ |
| `detach(ids=None)` | ✅ | ✅ | ✅ |
| `sync(ids, detaching=True)` | ✅ | ✅ (no `detaching`) | ❌ |
| `toggle(ids)` | ✅ | ❌ | ❌ |
| `update_existing_pivot(id, attrs)` | ✅ | ❌ | ❌ |
| `with_pivot(*cols)` | ✅ | ✅ | ❌ |
| `where_pivot(col, op, val=None)` | ✅ | ❌ | ❌ |
| `find` / `find_many` | ✅ | ❌ | ❌ |

```python
await user.roles().attach(role_id)
await user.roles().attach(role_id, {'expires_at': when})          # pivot attributes
await user.roles().attach({r1: {'primary': True}, r2: {}})        # dict form
await user.roles().detach([role_id])                              # detach() = all
await user.roles().sync([1, 2, 3])                                # replace all
await user.roles().sync([1, 2], detaching=False)                  # add-only (no sync_without_detaching method)
await user.roles().toggle([1, 2])
await user.roles().update_existing_pivot(role_id, {'expires_at': when})
roles = await user.roles().with_pivot('expires_at').where_pivot('active', 1).get()
```

### 5.5 Eager loading, existence, counts

```python
# Eager load (STRING names only — no constraint callbacks)
users = await User.with_('posts', 'profile').get()
user  = await User.with_('posts').find(1)
posts = user.get_relation('posts')              # access loaded data (NOT user.posts)

# Lazy load onto retrieved model(s)
await user.load('posts', 'comments')
await user.load_missing('profile')              # skip already-loaded
await user.load_count('posts')                  # sets user.posts_count

# Existence constraints (EXISTS subqueries)
await User.has('posts').get()
await User.has('posts', '>=', 3).get()
await User.doesnt_have('posts').get()
await User.where_has('posts', lambda q: q.where('published', True)).get()
# also: or_has, or_doesnt_have, or_where_has

# Counts
users = await User.with_count('posts', 'comments').get()
for u in users: print(u.posts_count)
```

> Eager loading resolves the relation by calling `getattr(model, name)()` on the first row and
> matching on `relation.foreign_key`/`relation.local_key`. It is optimised for
> `has_one`/`has_many`-style relations; for exotic relations prefer explicit
> `await model.rel().get()`.

---

## 6. Collections

Query results are `Collection` (a `UserList`). Iterable, sliceable (`col[1:3]` → Collection),
`len(col)`, `col.data` for the raw list.

```python
users = await User.all()

# Presence / search
users.is_empty(); users.is_not_empty()
users.first(); users.first(lambda u: u.active); users.last(); users.nth(2)
users.contains('name', 'Alice'); users.doesnt_contain('status', 'banned')
users.first_where('age', '>=', 18); users.sole()          # sole() raises unless exactly 1

# Filtering / slicing
users.where('active', True); users.where_in('id', [1,2]); users.where_not_in('s', ['x'])
users.filter(pred); users.reject(pred)
users.take(10); users.skip(20); users.take_while(pred); users.skip_while(pred)

# Set ops / merge
users.diff(other); users.intersect(other); users.unique('email'); users.duplicates('email')
users.merge(other); users.concat(other); users.zip(other); users.collapse(); users.flatten(depth=None)

# Grouping / splitting
groups = users.group_by('country')                        # dict[key, Collection]
active, inactive = users.partition(lambda u: u.active)
chunks = users.split(3)
for chunk in users.chunk(100): ...
removed = users.splice(index, delete, [replacement])

# Transform
users.map(fn); users.flat_map(fn); users.map_with_keys(lambda u: (u.id, u.name))
users.map_into(UserDTO); users.pluck('name'); users.key_by('id')

# Stats
users.count(); users.sum('score'); users.avg('age'); users.min('age'); users.max('age')
users.median('age'); users.mode('country'); users.count_by(lambda u: u.country)
users.reduce(lambda acc, u: acc + u.score, 0)

# Pipelines / iteration
users.pipe(fn); users.tap(fn); users.when(flag, fn, default=fn2); users.unless(flag, fn)
users.each(fn); await users.each_async(async_fn); await users.map_async(async_fn)

# Mutation (in place)
users.push(x); users.prepend(x); users.pop(); users.shift(); users.forget(2)
users.shuffle(); users.random(); users.random(3); users.pad(10, placeholder)

# Ordering
users.sort_by('name'); users.sort_by(lambda u: (u.last, u.first)); users.sort_by_desc('created_at')

# Serialisation
users.to_array()          # list of dicts (calls each item's to_dict/to_array)
users.to_json()
users.only('id', 'name'); users.except_('password')
# NOTE: no .all() and no .to_dict_list() — use to_array() / list(users) / users.data
```

---

## 7. Change tracking

```python
user.name = 'Changed'
user.is_dirty(); user.is_dirty('name'); user.is_clean('email')
await user.save()
user.was_changed(); user.was_changed('name')     # what changed during the last save
user.get_changes()                                # {'name': 'Changed'}
user.get_original('name'); user.get_original()    # last-saved snapshot
user.get_key(); user.get_key_name()               # scalar, or dict for composite PK
```

---

## 8. Events & observers

| Event | When | Abortable (return `False`) |
|-------|------|:--:|
| `retrieved` | after load from DB | — |
| `saving` / `saved` | around create or update | saving |
| `creating` / `created` | around insert | creating |
| `updating` / `updated` | around update | updating |
| `deleting` / `deleted` | around delete (soft or hard) | deleting |
| `restoring` / `restored` | around soft-delete restore | restoring |
| `replicating` | during `replicate()` | — |

Observers also support `force_deleting` / `force_deleted`.

```python
# Single listener (register anywhere, e.g. at import time)
User.on('creating', lambda u: setattr(u, 'slug', slugify(u.name)))
User.on('deleting', lambda u: False if u.is_admin else None)   # returning False aborts
User.on('created',  lambda u: audit(u))                        # sync or async callbacks

# Observer class
from pyloquent import ModelObserver
class UserObserver(ModelObserver):
    async def creating(self, user): user.slug = slugify(user.name)
    async def updating(self, user):
        if user.is_dirty('email'): user.email_verified_at = None
    async def deleted(self, user): await cleanup(user)

User.observe(UserObserver())
```

`EventDispatcher` (all classmethods): `listen`, `listen_for_model`, `dispatch`, `forget`,
`forget_model`, `has_listeners`, `model_has_listeners`. Listener exceptions are caught and
logged, not raised. The `@observes('created', 'updated')` decorator tags a function with the
events it handles.

> **Test hygiene:** listeners registered via `Model.on(...)` persist at class level. Reset
> them between tests (`EventDispatcher.forget_model(Model)`) or use per-module model classes.

---

## 9. Soft deletes

```python
from datetime import datetime
from typing import Optional
from pyloquent import Model, SoftDeletes

class Post(Model, SoftDeletes):
    __table__ = 'posts'
    id: Optional[int] = None
    title: str
    deleted_at: Optional[datetime] = None      # the deleted-at column is required

await post.delete()          # soft delete → sets deleted_at; fires deleting/deleted
await post.restore()         # fires restoring/restored; False if not trashed
await post.force_delete()    # permanent
post.trashed()               # bool

# Query variants (classmethods)
await Post.with_trashed().get()      # include trashed
await Post.only_trashed().get()      # only trashed
await Post.without_trashed().get()   # default (excludes trashed)

# Bulk (return coroutines — must await)
await Post.restore_trashed([1, 2, 3])         # NOTE: not restore_all
await Post.force_delete_trashed([4, 5])
```

Customise the column with `__deleted_at_column__ = 'archived_at'`. The soft-delete WHERE
filter is the global scope named `"soft_deletes"`.

---

## 10. Advanced model features

### 10.1 Single Table Inheritance (STI)

```python
class Animal(Model):
    __table__ = 'animals'; __fillable__ = ['name', 'type']
    id: Optional[int] = None; name: str; type: str = 'animal'

class Dog(Animal):
    __discriminator__ = 'type'; __discriminator_value__ = 'dog'
class Cat(Animal):
    __discriminator__ = 'type'; __discriminator_value__ = 'cat'

await Dog.query.get()     # WHERE type = 'dog'  (auto global scope)
await Cat.query.get()     # WHERE type = 'cat'
await Animal.query.get()  # no discriminator scope
```

Subclasses inherit the parent's `__table__` automatically.

### 10.2 Composite primary keys

```python
class OrderItem(Model):
    __table__ = 'order_items'
    __primary_key__ = ['order_id', 'product_id']
    __incrementing__ = False
    __fillable__ = ['order_id', 'product_id', 'quantity']
    order_id: int; product_id: int; quantity: int = 1

item = OrderItem(order_id=1, product_id=42, quantity=3)
await item.save()
item.get_key()        # {'order_id': 1, 'product_id': 42}
await item.delete()   # DELETE WHERE order_id=1 AND product_id=42
```

### 10.3 Hybrid properties

```python
from pyloquent import hybrid_property
from pyloquent.query.expression import RawExpression

class User(Model):
    first_name: str; last_name: str

    @hybrid_property
    def full_name(self) -> str:                    # instance getter
        return f'{self.first_name} {self.last_name}'

    @full_name.expression
    @classmethod
    def full_name(cls):                            # class-level SQL expression
        return RawExpression("first_name || ' ' || last_name")

User(first_name='Jane', last_name='Doe').full_name   # 'Jane Doe'
User.full_name                                        # RawExpression (for select_raw/where_raw)
```

### 10.4 Custom type decorators

```python
from pyloquent import TypeDecorator, register_type, JSONType, CommaSeparatedType

class EncryptedType(TypeDecorator):
    impl = 'TEXT'
    def process_bind_param(self, value, dialect=None):   return encrypt(value)   # Python → DB
    def process_result_value(self, value, dialect=None): return decrypt(value)   # DB → Python

register_type('encrypted', EncryptedType())

class Secret(Model):
    __casts__ = {'api_key': 'encrypted', 'meta': JSONType()}   # name or instance
    api_key: Optional[str] = None
    meta: Optional[dict] = None
```

Built-ins are pre-registered as `'json'` (`JSONType`) and `'comma_separated'`
(`CommaSeparatedType`).

### 10.5 Identity map

```python
from pyloquent import IdentityMap

async with IdentityMap.session() as imap:          # cleared on exit
    u1 = await User.query.with_identity_map(imap).find(1)
    u2 = await User.query.with_identity_map(imap).find(1)
    assert u1 is u2                                 # same object, no re-hydration

# Manual
imap = IdentityMap()
imap.register(OrderItem, {'order_id': 1, 'product_id': 42}, item)
imap.get(OrderItem, {'order_id': 1, 'product_id': 42})     # composite keys OK
imap.evict(User, 1); imap.clear(); len(imap); (User, 1) in imap
```

---

## 11. Schema & migrations

### 11.1 CLI

```bash
pyloquent make:model User                     # --table -t, --migration -m, --path, --migrations-path
pyloquent make:model User --migration
pyloquent make:migration create_users_table --create        # --table -t, --create -c
pyloquent make:migration create_users_table --model app.models.User   # generate from a model
pyloquent migrate                             # --path -p (default 'migrations'), --config
pyloquent migrate:rollback --steps 3          # --steps -s (default 1)
pyloquent migrate:status
pyloquent migrate:fresh                       # reset + re-run
pyloquent migrate:diff update_users_table --model app.models.User --config database_config.py
```

`--config` points to a JSON file, or a `.py` exposing a `DATABASE` dict. Model import path
accepts `pkg.mod.Class` or `pkg.mod:Class`. `migrate:diff` adds columns present on the model
but missing in the DB and drops columns removed from the model.

### 11.2 Migration class

```python
from pyloquent.migrations import Migration
from pyloquent.schema import SchemaBuilder

class CreateUsersTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create('users', lambda table: (
            table.id(),
            table.string('name'),
            table.string('email').unique(),
            table.string('password'),
            table.timestamp('email_verified_at').nullable(),
            table.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop('users')
```

`SchemaBuilder`: `create(table, cb, temporary=False)`, `create_if_not_exists`, `table(name, cb)`
(alter), `drop`, `drop_if_exists`, `rename(from, to)`, `statement(sql, bindings=None)` (raw
DDL), `has_table`, `has_column`, `has_index`, `get_tables`, `get_columns`, `get_indexes`,
`get_foreign_keys`. `MigrationRunner`: `run`, `rollback(steps=1)`, `reset`, `status`, `fresh`.

### 11.3 Blueprint columns

IDs: `id(col='id')`, `increments`, `big_increments`, `medium/small/tiny_increments`,
`foreign_id(col)`, `foreign_id_for(model, col=None)`, `foreign_uuid`, `foreign_ulid`.

Numbers: `integer(col, auto_increment=False, unsigned=False)`, `big_integer`, `medium_integer`,
`small_integer`, `tiny_integer`, `unsigned_integer` (+ `unsigned_*_integer`),
`unsigned_big_integer`, `float_(col, precision=53)`, `double`, `decimal(col, total=8, places=2)`.

Strings/binary/JSON: `char(col, length=255)`, `string(col, length=255)`, `text`, `medium_text`,
`long_text`, `binary`, `json`, `jsonb`.

Dates: `date`, `date_time(col, precision=0)`, `date_time_tz`, `time`, `time_tz`, `timestamp`,
`timestamp_tz`, `timestamps(precision=0)`, `timestamps_tz`, `year`,
`soft_deletes(col='deleted_at')`, `soft_deletes_tz`.

Special: `boolean`, `enum(col, allowed)`, `set_(col, allowed)`, `uuid`, `ulid`, `ip_address`,
`mac_address`, `remember_token()`, `vector(col, dimensions)`.

Morphs (return `List[Column]`): `morphs(name)`, `nullable_morphs`, `uuid_morphs`,
`nullable_uuid_morphs`, `ulid_morphs`, `nullable_ulid_morphs`.

> `float_` and `set_` carry trailing underscores. `timestamps`, `timestamps_tz`, and all
> `*morphs` return `List[Column]`; most other column methods return a single `Column`.

### 11.4 Column modifiers (chainable)

```python
table.string('email').unique().nullable(False)
table.integer('views').unsigned().default(0).index()
table.string('avatar').default('default.png').comment('avatar path')
table.string('phone').after('email')          # MySQL positioning
```

Flag modifiers: `nullable()` (default True), `unsigned()`, `primary()`, `auto_increment()`,
`unique()`, `index()`, `first()`, `change()`. Value modifiers: `default(v)`, `comment(s)`,
`after(col)`, `charset(s)`, `collation(s)`, `virtual_as(expr)`, `stored_as(expr)`, `srid(v)`.

### 11.5 Indexes & foreign keys

```python
table.primary(['a', 'b']); table.unique('email'); table.index(['a','b'], name='idx')
table.full_text('body'); table.spatial_index('geom')

table.foreign('user_id').references('id').on('users').on_delete('cascade')
table.foreign('team_id').references('id').on('teams').cascade_on_delete()   # + cascade_on_update,
    # null_on_delete, restrict_on_delete, no_action_on_delete, on_update(action)
```

### 11.6 Altering existing tables

```python
class AddPhoneToUsers(Migration):
    async def up(self, schema):
        await schema.table('users', lambda t: [
            t.string('phone').nullable(),          # ADD COLUMN
            t.index('phone'),
        ])
    async def down(self, schema):
        await schema.table('users', lambda t: [
            t.drop_index(['phone']),
            t.drop_column('phone'),
        ])
```

Drops/renames: `drop_column(cols)`, `rename_column(from, to)`, `drop_index(cols_or_name)`,
`drop_unique`, `drop_primary`, `drop_foreign`, `rename_index`, `drop_timestamps`,
`drop_soft_deletes`, `drop_remember_token`, `drop_morphs(name)`,
`drop_constrained_foreign_id(col)` (drops FK + column). Modify a column with `.change()`
(PostgreSQL & MySQL). Use `schema.statement(...)` for engine-specific DDL (PostgreSQL RLS,
triggers, extensions, materialised views).

> **SQLite caveat:** `ADD COLUMN`, `RENAME COLUMN` (≥3.25), `DROP COLUMN` (≥3.35) work;
> dropping a PK/FK, renaming an index, or `.change()` raise `NotImplementedError` — recreate
> the table (create new → copy → drop old → rename).

### 11.7 Model-based generation

`pyloquent make:migration <name> --model pkg.mod:Model` generates a `create` migration from a
model's fields (`pyloquent.migrations.generator.generate_create_migration`). Field annotations
map to columns: `str → string`, `int → integer`, `Optional[...] → .nullable()`, literal
defaults → `.default(...)`, enum defaults → their `.value`. Required (non-optional) fields emit
an explicit `.nullable(False)`. A declared maximum string length —
`Annotated[str, MaxLen(64)]`, `Field(max_length=64)`, or `StringConstraints(max_length=64)`,
including inside `Optional[Annotated[...]]` — becomes `table.string(col, 64)`.

Constraints Pydantic cannot express in field types are declared on the model and emitted into
the generated `create` migration:

```python
from pyloquent import Model, ForeignKey, Index, Unique

class Device(Model):
    __table__ = 'devices'
    __primary_key__ = ['tenant_id', 'id']
    __incrementing__ = False

    __foreign_keys__ = [
        ForeignKey('tenant_id', references='tenants.id', on_delete='cascade'),
        # Composite reference: 'table.(col_a, col_b)'
        ForeignKey(['tenant_id', 'org_unit_id'],
                   references='org_units.(tenant_id, id)', on_delete='cascade'),
    ]
    __uniques__ = [Unique(['tenant_id', 'serial'])]
    __indexes__ = [Index(['tenant_id', 'last_seen_at'])]

    tenant_id: int
    id: int
    org_unit_id: int
    serial: Annotated[str, MaxLen(64)]
```

`ForeignKey(columns, references, on_delete=None, on_update=None, name=None)` — `references` is
`'table.column'` or `'table.(col_a, col_b)'`. `Index`/`Unique` take `(columns, name=None)`.
Generate several models at once with `generate_create_migrations([...])`, which
topologically sorts tables so FK targets are created first and raises `ValueError` on a cycle
(SQLite/D1 fold FKs into `CREATE TABLE`, so cycles must be broken by hand).

> These declarations are honoured only by the **create** generator. `migrate:diff` reconciles
> added/dropped **columns** only — it does not manage constraint changes.

---

## 12. Factories

```python
from pyloquent import Factory
import random

class UserFactory(Factory[User]):
    model = User
    def definition(self):
        return {
            'name': self.faker.name(),
            'email': self.faker.unique.email(),
            'age': random.randint(18, 65),
            'is_active': True,
        }
    def draft(self):                       # a "state" helper
        return self.state({'status': 'draft'})

# Instance API
user  = await UserFactory().create()
user  = await UserFactory().create({'name': 'Alice'})     # overrides
users = await UserFactory().create_many(10)
u     = UserFactory().make()                              # unsaved
draft = await UserFactory().draft().create()

# Classmethod batch helpers
users = await UserFactory.create_batch(5, is_active=True)
made  = UserFactory.make_batch(3)
```

Requires `pip install pyloquent[factory]` (Faker). `self.faker` is lazy. Helpers:
`state(dict)`, `count(n)`, `sequence(cb)`, `make/make_many`, `create/create_many`, plus
`random_int/float/string/bool/date/datetime/choice/choices`. No `has()`/`for_()`/after-hooks;
compose relationships manually after `create()`.

> **Instantiate the factory.** `make`/`create`/`create_many`/`state`/`count` are **instance**
> methods — call `UserFactory().create()` (with parens). Only `create_batch`/`make_batch` are
> classmethods. (The shipped docs' `UserFactory.create()` without parens will not work.)

---

## 13. Cloudflare D1

Two modes: **HTTP** (`D1Connection`, driver `d1`) for external apps/CI, and **Worker binding**
(`D1BindingConnection`, driver `d1_binding`) for Python Workers on the edge runtime. Both use
`SQLiteGrammar`.

### 13.1 HTTP API

```python
manager.add_connection('default', {
    'driver': 'd1',
    'api_token': '...', 'account_id': '...', 'database_id': '...',
}, default=True)
await manager.connect()
users = await User.all()          # identical to any other driver
```

### 13.2 Native Worker binding (Python Workers)

`wrangler.jsonc` (Python Workers **require** `compatibility_flags: ["python_workers"]`):

```jsonc
{
  "name": "my-pyloquent-worker",
  "main": "src/entry.py",
  "compatibility_flags": ["python_workers"],
  "compatibility_date": "2026-04-08",
  "d1_databases": [{ "binding": "DB", "database_name": "NAME", "database_id": "ID" }]
}
```

```python
# src/entry.py
from workers import Response, WorkerEntrypoint
from pyloquent import ConnectionManager, Model
from pyloquent.database.manager import set_manager

class Default(WorkerEntrypoint):
    async def fetch(self, request):
        manager = ConnectionManager.from_binding(self.env.DB)   # no await connect() needed
        set_manager(manager)
        users = await User.where('active', True).order_by('name').get()
        return Response.json(users.to_array())                  # use to_array() (not to_dict_list)
```

`from_binding(binding, name='default')` builds a `D1BindingConnection`, marks it connected,
and sets it as default. Equivalent config form: `{'driver': 'd1_binding', 'binding': env.DB}`.

### 13.3 Low-level binding APIs

Worker bindings have **no `BEGIN`/`COMMIT`**; `manager.transaction()` buffers statements and
flushes via `db.batch()`.

```python
from pyloquent.d1.binding import D1BindingConnection, D1Statement

conn = D1BindingConnection(env.DB); await conn.connect()

results = await conn.batch([                       # atomic multi-statement
    ("INSERT INTO users (name) VALUES (?)", ["Alice"]),
    ("SELECT COUNT(*) AS n FROM users", None),
])
await conn.execute_many("INSERT INTO products (name, price) VALUES (?, ?)",
                        [["A", 9.99], ["B", 19.99]])          # single round-trip
await conn.exec("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, msg TEXT)")  # raw DDL
data = await conn.dump()                                       # bytes — full SQLite file
tables = await conn.get_tables(); cols = await conn.get_columns('users')
rows = await conn.table('users').where('active', True).get()

stmt = D1Statement(conn, "SELECT * FROM users WHERE id = ?").bind(1)
row  = await stmt.first(); rows = await stmt.all(); n = await stmt.run()
```

### 13.4 Pyodide / browser / Python Workers

Pyloquent ships as a pure-Python wheel (installs via `micropip.install("pyloquent")`).
Optional drivers import lazily, so the core import needs only `pydantic` + `aiosqlite`.
Under WASM (no threads/sockets): **use the D1 binding** (`d1_binding`) — `aiosqlite` is
unreliable (needs threads) and `asyncpg`/`aiomysql` cannot open TCP sockets.

---

## 14. FastAPI integration

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pyloquent import ConnectionManager
from pyloquent.database.manager import set_manager
from pyloquent.exceptions import ModelNotFoundException

manager = ConnectionManager()
manager.add_connection('default', {'driver': 'sqlite', 'database': 'app.db'}, default=True)

@asynccontextmanager
async def lifespan(app: FastAPI):
    set_manager(manager); await manager.connect()
    yield
    await manager.disconnect()

app = FastAPI(lifespan=lifespan)

@app.get('/users')
async def list_users(page: int = 1):
    return await User.paginate(per_page=20, page=page)

@app.get('/users/{id}', response_model=User)      # __hidden__ fields are stripped from the response
async def get_user(id: int):
    try:
        return await User.find_or_fail(id)
    except ModelNotFoundException:
        raise HTTPException(404, 'User not found')
```

A Pyloquent model *is* a Pydantic model — use it directly as request body and `response_model`.
`__hidden__` (e.g. `password`) is enforced by the core serialiser, so it never leaks even when
the same model is accepted as input.

---

## 15. Exceptions

| Exception | Raised when | Attributes |
|-----------|-------------|------------|
| `PyloquentException` | base class | — |
| `QueryException` | query/connection failure | `.sql`, `.bindings` |
| `ModelNotFoundException` | `find_or_fail` / `first_or_fail` misses | `.model_class`, `.identifier` |
| `RelationNotFoundException` | eager-loading an undefined relation | `.model_class`, `.relation` |
| `MassAssignmentException` | filling a guarded/non-fillable key | `.key`, `.model_class` |

```python
from pyloquent import (
    PyloquentException, QueryException, ModelNotFoundException, RelationNotFoundException,
)
from pyloquent.exceptions import MassAssignmentException
```

---

## 16. Gotchas & doc corrections

The repo's `README.md` / `DOCUMENTATION.md` contain a few patterns that are **not** in the
shipped code. Follow this file:

- **No local scopes / no `boot()`.** `def scope_published(self, query)` + `Post.published()`
  and `@classmethod def boot(cls)` are not implemented. Use global scopes
  ([§4.13](#413-global-scopes)); `add_global_scope` exists only on the `SoftDeletes` trait.
- **`with_()` is string-only.** `User.with_({'posts': lambda q: ...})` is unsupported. Filter
  after loading, or query the relation directly with constraints.
- **Access eager-loaded data via `get_relation('posts')`**, not `user.posts` (that returns the
  method). See [§5.5](#55-eager-loading-existence-counts).
- **`Collection.all()` and `Collection.to_dict_list()` do not exist.** Use `to_array()`,
  `to_json()`, `list(col)`, or `col.data`. (D1 examples referencing `to_dict_list()` are wrong.)
- **`pluck` takes one column** on both `QueryBuilder` and `Collection` — no key/value 2-arg form.
- **PostgreSQL/MySQL use `user`**, not `username`.
- **Builder `update()`/`delete()` need a WHERE clause** or they raise — use
  `update_all`/`delete_all`/`truncate`.
- **Bulk soft-delete methods are `restore_trashed()` / `force_delete_trashed()`** (return
  coroutines to await); there is no `restore_all`.
- **`MorphToMany.sync` has no `detaching` arg** and `MorphedByMany` has no `sync` at all; there
  is no `sync_without_detaching` anywhere (use `BelongsToMany.sync(ids, detaching=False)`).
- **`BelongsTo.associate/dissociate` are async; `MorphTo`'s are sync.**

---

## Quick reference — imports

```python
from pyloquent import (
    Model, Collection, QueryBuilder, ConnectionManager,
    SoftDeletes, Factory,
    CacheManager, MemoryStore, FileStore, RedisStore,
    Migration, MigrationRunner, MigrationCreator, SchemaBuilder, Blueprint,
    EventDispatcher, ModelObserver, observes,
    hybrid_property, IdentityMap, WindowFrame,
    TypeDecorator, JSONType, CommaSeparatedType, register_type,
    D1BindingConnection, D1Connection, D1HttpClient, D1Statement,
    SyncConnectionManager, SyncQueryProxy, run_sync,
    # relations: HasOne, HasMany, BelongsTo, BelongsToMany, HasOneThrough,
    #            HasManyThrough, MorphOne, MorphMany, MorphTo, MorphToMany, MorphedByMany
    ModelNotFoundException, QueryException, RelationNotFoundException, PyloquentException,
)
from pyloquent.database.manager import set_manager, get_manager
from pyloquent.query.expression import RawExpression
from pyloquent.sync import sync
```
