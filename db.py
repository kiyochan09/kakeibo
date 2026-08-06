import hashlib
import os
import sqlite3
import uuid
from datetime import datetime, timezone

from classifier import classify_item, is_adjustment, load_keywords

DB_PATH = os.path.join(os.path.dirname(__file__), "receipts.db")
DEFAULT_CATEGORIES = ["食費", "雑費", "介護費"]
MANUAL_RAW_CATEGORY = "manual"

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedupe_key TEXT UNIQUE NOT NULL,
  date TEXT NOT NULL,
  month TEXT NOT NULL,
  store TEXT NOT NULL,
  raw_category TEXT,
  name TEXT NOT NULL,
  amount REAL NOT NULL,
  category TEXT NOT NULL DEFAULT '未分類',
  source_file TEXT,
  imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_month ON items(month);
CREATE INDEX IF NOT EXISTS idx_items_store ON items(store, id);

CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT,
  imported_at TEXT NOT NULL,
  row_count INTEGER NOT NULL,
  new_row_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS store_groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS store_group_map (
  store TEXT PRIMARY KEY,
  group_id INTEGER NOT NULL REFERENCES store_groups(id)
);

CREATE TABLE IF NOT EXISTS categories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS entry_templates (
  store TEXT PRIMARY KEY,
  category TEXT NOT NULL,
  amount REAL,
  memo TEXT
);
"""


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    conn.executescript(SCHEMA)
    conn.commit()

    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(items)")}
    if "category_override" not in existing_cols:
        conn.execute("ALTER TABLE items ADD COLUMN category_override INTEGER NOT NULL DEFAULT 0")
        conn.commit()

    n = conn.execute("SELECT COUNT(*) AS n FROM categories").fetchone()["n"]
    if n == 0:
        conn.executemany(
            "INSERT OR IGNORE INTO categories (name) VALUES (?)",
            [(c,) for c in DEFAULT_CATEGORIES],
        )
        conn.commit()
    conn.close()


def month_of(date_str):
    return date_str.replace("/", "-")[:7]


def _scope_clause(month=None, year=None):
    """Common (month OR year) filter used by several queries. A specific
    month always wins over a year filter when both are given."""
    if month:
        return "month = ?", [month]
    if year:
        return "month LIKE ?", [f"{year}-%"]
    return "1=1", []


def insert_items(items, source_file):
    """Insert parsed+rescaled line items, skipping ones already stored.

    Dedupe key is derived from the row's own content plus how many times
    identical content has already been seen in this same parse, so
    re-uploading the same file is a no-op, while legitimately repeated
    lines within one receipt (e.g. the same item bought twice) each get
    their own slot.
    """
    conn = get_conn()
    now = datetime.now(timezone.utc).isoformat()
    seen_counts = {}
    inserted = 0
    for it in items:
        content_key = "|".join(
            [it["date"], it["store"], it["raw_category"], it["name"], f'{it["amount"]:.4f}']
        )
        occurrence = seen_counts.get(content_key, 0)
        seen_counts[content_key] = occurrence + 1
        dedupe_key = hashlib.sha256(f"{content_key}::{occurrence}".encode("utf-8")).hexdigest()
        cur = conn.execute(
            """INSERT OR IGNORE INTO items
               (dedupe_key, date, month, store, raw_category, name, amount, category, source_file, imported_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, '未分類', ?, ?)""",
            (
                dedupe_key,
                it["date"],
                month_of(it["date"]),
                it["store"],
                it["raw_category"],
                it["name"],
                it["amount"],
                source_file,
                now,
            ),
        )
        inserted += cur.rowcount
    conn.commit()
    conn.close()
    return inserted


def record_import(filename, row_count, new_row_count):
    conn = get_conn()
    conn.execute(
        "INSERT INTO imports (filename, imported_at, row_count, new_row_count) VALUES (?, ?, ?, ?)",
        (filename, datetime.now(timezone.utc).isoformat(), row_count, new_row_count),
    )
    conn.commit()
    conn.close()


def reclassify_all():
    """Recompute category for every stored line, in store+insertion order so
    that discount/tax adjustment lines still inherit the category of the
    item before them.

    Manually-entered expenses (raw_category == MANUAL_RAW_CATEGORY) and
    lines the user has explicitly recategorized (category_override = 1)
    carry a user-chosen category and are left untouched, aside from
    feeding the carry-forward state for any adjustment row that happens
    to follow one.
    """
    keywords = load_keywords()
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, store, name, raw_category, category, category_override "
        "FROM items ORDER BY store, id"
    ).fetchall()
    last_category_by_store = {}
    updates = []
    for row in rows:
        store = row["store"]
        if row["raw_category"] == MANUAL_RAW_CATEGORY or row["category_override"]:
            last_category_by_store[store] = row["category"]
            continue
        if is_adjustment(row["name"], row["raw_category"]):
            cat = last_category_by_store.get(store, "未分類")
        else:
            cat = classify_item(row["name"], row["raw_category"], store, keywords)
            last_category_by_store[store] = cat
        updates.append((cat, row["id"]))
    conn.executemany("UPDATE items SET category = ? WHERE id = ?", updates)
    conn.commit()
    conn.close()


def set_item_category(item_id, category):
    """User override: pin this line's category so future reclassify_all()
    passes leave it alone."""
    conn = get_conn()
    conn.execute(
        "UPDATE items SET category = ?, category_override = 1 WHERE id = ?",
        (category, item_id),
    )
    conn.commit()
    conn.close()


def search_items(keyword=None, date=None, store=None, category=None, month=None, limit=300):
    clauses = []
    params = []
    if keyword:
        clauses.append("name LIKE ?")
        params.append(f"%{keyword}%")
    if date:
        clauses.append("date LIKE ?")
        params.append(f"{date}%")
    if store:
        clauses.append("store LIKE ?")
        params.append(f"%{store}%")
    if category:
        clauses.append("category = ?")
        params.append(category)
    if month:
        clauses.append("month = ?")
        params.append(month)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = get_conn()
    rows = conn.execute(
        f"SELECT * FROM items {where} ORDER BY date DESC, store, id LIMIT ?",
        (*params, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_template(store, category, amount, memo):
    conn = get_conn()
    conn.execute(
        "INSERT INTO entry_templates (store, category, amount, memo) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(store) DO UPDATE SET category = excluded.category, "
        "amount = excluded.amount, memo = excluded.memo",
        (store, category, amount, memo),
    )
    conn.commit()
    conn.close()


def get_templates():
    conn = get_conn()
    rows = conn.execute("SELECT * FROM entry_templates ORDER BY store").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_template(store):
    conn = get_conn()
    row = conn.execute("SELECT * FROM entry_templates WHERE store = ?", (store,)).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_template(store):
    conn = get_conn()
    conn.execute("DELETE FROM entry_templates WHERE store = ?", (store,))
    conn.commit()
    conn.close()


def insert_manual_entry(date, store, amount, category, memo=""):
    conn = get_conn()
    now = datetime.now(timezone.utc).isoformat()
    dedupe_key = f"manual:{uuid.uuid4().hex}"
    conn.execute(
        """INSERT INTO items
           (dedupe_key, date, month, store, raw_category, name, amount, category, source_file, imported_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            dedupe_key,
            date,
            month_of(date),
            store,
            MANUAL_RAW_CATEGORY,
            memo or store,
            amount,
            category,
            "(手入力)",
            now,
        ),
    )
    conn.commit()
    conn.close()


def get_manual_items(month=None, year=None):
    clause, params = _scope_clause(month, year)
    conn = get_conn()
    rows = conn.execute(
        f"SELECT * FROM items WHERE raw_category = ? AND {clause} ORDER BY date, id",
        [MANUAL_RAW_CATEGORY, *params],
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_manual_entry(item_id, date, store, amount, category, memo):
    conn = get_conn()
    conn.execute(
        "UPDATE items SET date = ?, month = ?, store = ?, amount = ?, category = ?, name = ? "
        "WHERE id = ? AND raw_category = ?",
        (date, month_of(date), store, amount, category, memo or store, item_id, MANUAL_RAW_CATEGORY),
    )
    conn.commit()
    conn.close()


def delete_manual_item(item_id):
    conn = get_conn()
    conn.execute("DELETE FROM items WHERE id = ? AND raw_category = ?", (item_id, MANUAL_RAW_CATEGORY))
    conn.commit()
    conn.close()


def update_item(item_id, store=None, name=None, amount=None):
    fields = []
    values = []
    if store:
        fields.append("store = ?")
        values.append(store)
    if name:
        fields.append("name = ?")
        values.append(name)
    if amount is not None:
        fields.append("amount = ?")
        values.append(amount)
    if not fields:
        return
    values.append(item_id)
    conn = get_conn()
    conn.execute(f"UPDATE items SET {', '.join(fields)} WHERE id = ?", values)
    conn.commit()
    conn.close()


def get_blank_store_items(month=None, year=None):
    clause, params = _scope_clause(month, year)
    conn = get_conn()
    rows = conn.execute(
        f"SELECT * FROM items WHERE trim(store) = '' AND {clause} ORDER BY date, id", params
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_unclassified_items():
    """All-time, not month/year scoped: this feeds the always-on maintenance
    list on the search/fix page, not a period report."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM items WHERE category = '未分類' ORDER BY date, store, id"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fix_blank_store_by_date(date, store):
    """Assign store to every still-blank-store line on that date at once —
    those lines are assumed to be one shopping trip / receipt."""
    conn = get_conn()
    cur = conn.execute("UPDATE items SET store = ? WHERE trim(store) = '' AND date = ?", (store, date))
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def get_categories():
    conn = get_conn()
    rows = conn.execute("SELECT name FROM categories ORDER BY id").fetchall()
    conn.close()
    return [r["name"] for r in rows]


def add_category(name):
    conn = get_conn()
    conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))
    conn.commit()
    conn.close()


def delete_category(name):
    """No-op if the category is still referenced by stored items."""
    conn = get_conn()
    in_use = conn.execute("SELECT COUNT(*) AS n FROM items WHERE category = ?", (name,)).fetchone()["n"]
    if in_use == 0:
        conn.execute("DELETE FROM categories WHERE name = ?", (name,))
        conn.commit()
    conn.close()
    return in_use == 0


def get_category_usage():
    conn = get_conn()
    rows = conn.execute("SELECT category, COUNT(*) AS n FROM items GROUP BY category").fetchall()
    conn.close()
    return {r["category"]: r["n"] for r in rows}


def get_months():
    conn = get_conn()
    rows = conn.execute("SELECT DISTINCT month FROM items ORDER BY month").fetchall()
    conn.close()
    return [r["month"] for r in rows]


def get_years():
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT substr(month, 1, 4) AS year FROM items ORDER BY year"
    ).fetchall()
    conn.close()
    return [r["year"] for r in rows]


def get_items(month=None, year=None):
    clause, params = _scope_clause(month, year)
    conn = get_conn()
    rows = conn.execute(
        f"SELECT * FROM items WHERE {clause} ORDER BY date, store, id", params
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_daily_store_totals(month=None, year=None):
    """One row per (date, store) — i.e. one purchase trip — ordered by date,
    for a date-ordered store/amount list."""
    clause, params = _scope_clause(month, year)
    conn = get_conn()
    rows = conn.execute(
        f"SELECT date, store, SUM(amount) AS amount FROM items WHERE {clause} "
        "GROUP BY date, store ORDER BY date, store",
        params,
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_monthly_category_totals():
    conn = get_conn()
    rows = conn.execute(
        "SELECT month, category, SUM(amount) AS total FROM items GROUP BY month, category ORDER BY month"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_imports():
    conn = get_conn()
    rows = conn.execute(
        "SELECT filename, imported_at, row_count, new_row_count FROM imports ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_item_count():
    conn = get_conn()
    n = conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"]
    conn.close()
    return n


def get_distinct_stores():
    conn = get_conn()
    rows = conn.execute("SELECT DISTINCT store FROM items ORDER BY store").fetchall()
    conn.close()
    return [r["store"] for r in rows]


def rename_store(old_name, new_name):
    """Rename a store across every stored line. If new_name already exists
    (e.g. merging two variants of the same store), items simply combine
    under it; the new name's existing group assignment (if any) wins over
    the old one's."""
    conn = get_conn()
    conn.execute("UPDATE items SET store = ? WHERE store = ?", (new_name, old_name))
    existing_new = conn.execute(
        "SELECT 1 FROM store_group_map WHERE store = ?", (new_name,)
    ).fetchone()
    if existing_new is None:
        conn.execute(
            "UPDATE store_group_map SET store = ? WHERE store = ?", (new_name, old_name)
        )
    else:
        conn.execute("DELETE FROM store_group_map WHERE store = ?", (old_name,))
    conn.commit()
    conn.close()


def create_group(name):
    conn = get_conn()
    conn.execute("INSERT OR IGNORE INTO store_groups (name) VALUES (?)", (name,))
    conn.commit()
    conn.close()


def delete_group(group_id):
    conn = get_conn()
    conn.execute("DELETE FROM store_group_map WHERE group_id = ?", (group_id,))
    conn.execute("DELETE FROM store_groups WHERE id = ?", (group_id,))
    conn.commit()
    conn.close()


def get_groups():
    conn = get_conn()
    rows = conn.execute("SELECT id, name FROM store_groups ORDER BY name").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def assign_store_group(store, group_id):
    conn = get_conn()
    if group_id is None:
        conn.execute("DELETE FROM store_group_map WHERE store = ?", (store,))
    else:
        conn.execute(
            "INSERT INTO store_group_map (store, group_id) VALUES (?, ?) "
            "ON CONFLICT(store) DO UPDATE SET group_id = excluded.group_id",
            (store, group_id),
        )
    conn.commit()
    conn.close()


def get_store_group_map():
    """store -> {"id": group_id, "name": group_name} for stores that have an assignment."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.store AS store, g.id AS group_id, g.name AS group_name "
        "FROM store_group_map m JOIN store_groups g ON g.id = m.group_id"
    ).fetchall()
    conn.close()
    return {r["store"]: {"id": r["group_id"], "name": r["group_name"]} for r in rows}
