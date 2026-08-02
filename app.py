import csv
import io
from datetime import datetime

from flask import Flask, redirect, render_template, request, send_file, url_for

import db
from classifier import is_adjustment, load_keywords, save_keywords

app = Flask(__name__)

UNCLASSIFIED = "未分類"
UNGROUPED_LABEL = "未設定"

# Categorical color slots, in the fixed order colors are assigned as
# categories are added (never reassigned to a different name later).
CATEGORY_COLOR_SLOTS = [f"cat-{i}" for i in range(1, 9)]

db.init_db()


def category_color_map(categories):
    mapping = {c: CATEGORY_COLOR_SLOTS[i % len(CATEGORY_COLOR_SLOTS)] for i, c in enumerate(categories)}
    mapping[UNCLASSIFIED] = "cat-unclassified"
    return mapping


def decode_bytes(raw_bytes):
    for enc in ("utf-8-sig", "cp932", "shift_jis"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("文字コードを判定できませんでした（UTF-8 / Shift-JIS以外）")


def parse_rows(raw_bytes):
    """Parse item lines and rescale each receipt's line amounts to match its
    declared total (the 出金 value repeated on every line of that receipt).

    Line-level 単価×数量 is unreliable on its own: some stores (e.g. Aコープ,
    コメリ) record 値引 rows with 数量=0, which silently drops the discount
    when multiplied; other stores show tax-excluded unit prices against a
    tax-included receipt total. Rescaling each receipt's raw line amounts to
    sum to its declared total fixes both, while still letting individual
    lines carry a (proportional) amount for per-category attribution.
    """
    text = decode_bytes(raw_bytes)
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    rows = list(reader)
    items = []
    for row in rows[1:]:
        if len(row) < 10:
            continue
        date, company, branch, _phone, raw_category = row[0:5]
        out_amt = row[5] if len(row) > 5 else ""
        name = row[7].strip() if len(row) > 7 else ""
        price = row[8] if len(row) > 8 else ""
        qty = row[9] if len(row) > 9 else ""
        if not name or not date.strip():
            continue
        try:
            price_v = float(price) if price else 0.0
            qty_v = float(qty) if qty else 0.0
        except ValueError:
            continue
        multiplier = qty_v if qty_v != 0 else 1.0
        store_key = (company.strip() + " " + branch.strip()).strip()
        try:
            declared_total = float(out_amt) if out_amt.strip() else None
        except ValueError:
            declared_total = None
        items.append(
            {
                "date": date.strip(),
                "store": store_key,
                "raw_category": raw_category.strip(),
                "name": name,
                "raw_amount": price_v * multiplier,
                "amount": price_v * multiplier,
                "receipt_key": (date.strip(), store_key, out_amt.strip()),
                "declared_total": declared_total,
            }
        )
    rescale_to_declared_totals(items)
    return items


def rescale_to_declared_totals(items):
    receipts = {}
    for it in items:
        receipts.setdefault(it["receipt_key"], []).append(it)

    for lines in receipts.values():
        declared = lines[0]["declared_total"]
        raw_sum = sum(l["raw_amount"] for l in lines)
        if declared is None or raw_sum == 0:
            continue
        scale = declared / raw_sum
        for l in lines:
            l["amount"] = l["raw_amount"] * scale


def summarize(items, store_groups, all_categories):
    store_totals = {}
    store_category = {}
    category_totals = {c: 0.0 for c in all_categories}
    group_totals = {}
    group_category = {}
    unclassified = []

    for it in items:
        store_totals[it["store"]] = store_totals.get(it["store"], 0.0) + it["amount"]
        store_category.setdefault(it["store"], {c: 0.0 for c in all_categories})
        store_category[it["store"]][it["category"]] += it["amount"]
        category_totals[it["category"]] += it["amount"]

        group_name = store_groups.get(it["store"], {}).get("name", UNGROUPED_LABEL)
        group_totals[group_name] = group_totals.get(group_name, 0.0) + it["amount"]
        group_category.setdefault(group_name, {c: 0.0 for c in all_categories})
        group_category[group_name][it["category"]] += it["amount"]

        if it["category"] == UNCLASSIFIED and not is_adjustment(it["name"], it["raw_category"]):
            unclassified.append(it)

    grand_total = sum(category_totals.values())
    receipt_total = sum(it["amount"] for it in items if it["raw_category"] != db.MANUAL_RAW_CATEGORY)
    sorted_store_totals = dict(sorted(store_totals.items(), key=lambda kv: -kv[1]))
    sorted_group_totals = dict(sorted(group_totals.items(), key=lambda kv: -kv[1]))
    return {
        "store_totals": sorted_store_totals,
        "store_category": store_category,
        "category_totals": category_totals,
        "group_totals": sorted_group_totals,
        "group_category": group_category,
        "unclassified": unclassified,
        "grand_total": grand_total,
        "receipt_total": receipt_total,
        "max_store_total": max(sorted_store_totals.values()) if sorted_store_totals else 0.0,
        "max_category_total": max(category_totals.values()) if category_totals else 0.0,
        "max_group_total": max(sorted_group_totals.values()) if sorted_group_totals else 0.0,
    }


def build_daily_group_sections(month, store_groups):
    rows = db.get_daily_store_totals(month=month)
    by_group = {}
    order = []
    for row in rows:
        group_name = store_groups.get(row["store"], {}).get("name", UNGROUPED_LABEL)
        if group_name not in by_group:
            by_group[group_name] = []
            order.append(group_name)
        by_group[group_name].append(row)

    sections = [
        {"group": g, "rows": by_group[g], "total": sum(r["amount"] for r in by_group[g])}
        for g in order
    ]
    sections.sort(key=lambda s: -s["total"])
    return sections


def format_month(month):
    if not month or "-" not in month:
        return month
    y, m = month.split("-", 1)
    return f"{y}年{int(m)}月"


def build_monthly_table(all_categories):
    rows = db.get_monthly_category_totals()
    months = []
    by_month = {}
    for r in rows:
        m = r["month"]
        if m not in by_month:
            by_month[m] = {c: 0.0 for c in all_categories}
            months.append(m)
        by_month[m][r["category"]] = r["total"]
    months.sort()
    table = []
    for m in months:
        cats = by_month[m]
        table.append(
            {
                "month": m,
                "label": format_month(m),
                "categories": cats,
                "total": sum(cats.values()),
            }
        )
    max_total = max((row["total"] for row in table), default=0.0)
    return table, max_total


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "index.html",
        imports=db.get_imports(),
        item_count=db.get_item_count(),
    )


@app.route("/upload", methods=["POST"])
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return redirect(url_for("index"))
    raw = f.read()
    parsed = parse_rows(raw)
    inserted = db.insert_items(parsed, source_file=f.filename)
    db.reclassify_all()
    db.record_import(f.filename, row_count=len(parsed), new_row_count=inserted)
    return redirect(url_for("results"))


@app.route("/results")
def results():
    if db.get_item_count() == 0:
        return redirect(url_for("index"))

    month = request.args.get("month") or None
    store_groups = db.get_store_group_map()
    categories = db.get_categories()
    all_categories = categories + [UNCLASSIFIED]
    items = db.get_items(month=month)
    summary = summarize(items, store_groups, all_categories)
    monthly_table, monthly_max = build_monthly_table(all_categories)

    blank_store_items = db.get_blank_store_items(month=month)
    blank_store_counts_by_date = {}
    for it in blank_store_items:
        blank_store_counts_by_date[it["date"]] = blank_store_counts_by_date.get(it["date"], 0) + 1

    months = db.get_months()
    month_labels = {m: format_month(m) for m in months}

    return render_template(
        "results.html",
        categories=categories,
        all_categories=all_categories,
        category_colors=category_color_map(all_categories),
        months=months,
        month_labels=month_labels,
        selected_month=month,
        selected_month_label=format_month(month) if month else None,
        monthly_table=monthly_table,
        monthly_max=monthly_max,
        store_groups=store_groups,
        blank_store_items=blank_store_items,
        blank_store_counts_by_date=blank_store_counts_by_date,
        daily_group_sections=build_daily_group_sections(month, store_groups),
        manual_items=db.get_manual_items(month=month),
        review_items=items,
        today=datetime.now().strftime("%Y-%m-%d"),
        **summary,
    )


def results_redirect(month, anchor=None):
    url = url_for("results", month=month) if month else url_for("results")
    return redirect(f"{url}#{anchor}" if anchor else url)


@app.route("/results/set-category", methods=["POST"])
def results_set_category():
    item_id = request.form.get("item_id", "")
    category = request.form.get("category", "").strip()
    name = request.form.get("name", "").strip()
    also_keyword = request.form.get("also_keyword") == "1"
    month = request.form.get("month") or None

    if item_id.isdigit() and category in db.get_categories():
        db.set_item_category(int(item_id), category)
        if also_keyword and name:
            data = load_keywords()
            bucket = data["item_keywords"].setdefault(category, [])
            if name not in bucket:
                bucket.append(name)
            save_keywords(data)
            db.reclassify_all()

    return results_redirect(month, f"row-{item_id}" if item_id.isdigit() else "review-section")


@app.route("/confirm", methods=["POST"])
def confirm():
    keyword = request.form.get("keyword", "").strip()
    category = request.form.get("category", "")
    month = request.form.get("month") or None
    anchor = request.form.get("anchor") or None
    if keyword and category in db.get_categories():
        data = load_keywords()
        bucket = data["item_keywords"].setdefault(category, [])
        if keyword not in bucket:
            bucket.append(keyword)
        save_keywords(data)
        db.reclassify_all()
    return results_redirect(month, anchor)


@app.route("/items/update", methods=["POST"])
def items_update():
    item_id = request.form.get("item_id", "")
    store = request.form.get("store", "").strip()
    name = request.form.get("name", "").strip()
    month = request.form.get("month") or None
    anchor = request.form.get("anchor") or None
    if item_id.isdigit() and (store or name):
        db.update_item(int(item_id), store=store or None, name=name or None)
        db.reclassify_all()
    return results_redirect(month, anchor)


@app.route("/items/fix-store-by-date", methods=["POST"])
def fix_store_by_date():
    date = request.form.get("date", "").strip()
    store = request.form.get("store", "").strip()
    month = request.form.get("month") or None
    anchor = request.form.get("anchor") or None
    if date and store:
        db.fix_blank_store_by_date(date, store)
        db.reclassify_all()
    return results_redirect(month, anchor)


@app.route("/manual", methods=["POST"])
def manual():
    date = request.form.get("date", "").strip().replace("-", "/")
    store = request.form.get("store", "").strip()
    amount = request.form.get("amount", "").strip()
    category = request.form.get("category", "").strip()
    memo = request.form.get("memo", "").strip()
    month = request.form.get("month") or None

    if date and store and category in db.get_categories():
        try:
            amount_v = float(amount)
        except ValueError:
            amount_v = None
        if amount_v is not None:
            db.insert_manual_entry(date, store, amount_v, category, memo)

    return results_redirect(month, "manual-section")


@app.route("/manual/update", methods=["POST"])
def manual_update():
    item_id = request.form.get("item_id", "")
    date = request.form.get("date", "").strip().replace("-", "/")
    store = request.form.get("store", "").strip()
    amount = request.form.get("amount", "").strip()
    category = request.form.get("category", "").strip()
    memo = request.form.get("memo", "").strip()
    month = request.form.get("month") or None
    anchor = request.form.get("anchor") or None

    if item_id.isdigit() and date and store and category in db.get_categories():
        try:
            amount_v = float(amount)
        except ValueError:
            amount_v = None
        if amount_v is not None:
            db.update_manual_entry(int(item_id), date, store, amount_v, category, memo)

    return results_redirect(month, anchor)


@app.route("/manual/delete", methods=["POST"])
def manual_delete():
    item_id = request.form.get("item_id", "")
    month = request.form.get("month") or None
    anchor = request.form.get("anchor") or None
    if item_id.isdigit():
        db.delete_manual_item(int(item_id))
    return results_redirect(month, anchor)


@app.route("/categories/create", methods=["POST"])
def categories_create():
    name = request.form.get("name", "").strip()
    if name:
        db.add_category(name)
    return redirect(request.referrer or url_for("results"))


@app.route("/categories/delete", methods=["POST"])
def categories_delete():
    name = request.form.get("name", "").strip()
    if name:
        db.delete_category(name)
    return redirect(request.referrer or url_for("results"))


SEARCH_FILTER_FIELDS = ("q", "date", "store", "filter_category")


@app.route("/search")
def search():
    keyword = request.args.get("q", "").strip()
    date = request.args.get("date", "").strip()
    store = request.args.get("store", "").strip()
    filter_category = request.args.get("filter_category", "").strip()
    has_query = bool(keyword or date or store or filter_category)

    results = (
        db.search_items(keyword=keyword, date=date, store=store, category=filter_category)
        if has_query
        else []
    )

    return render_template(
        "search.html",
        keyword=keyword,
        date=date,
        store=store,
        filter_category=filter_category,
        has_query=has_query,
        results=results,
        categories=db.get_categories(),
        all_categories=db.get_categories() + [UNCLASSIFIED],
    )


@app.route("/search/set-category", methods=["POST"])
def search_set_category():
    item_id = request.form.get("item_id", "")
    category = request.form.get("category", "").strip()
    name = request.form.get("name", "").strip()
    also_keyword = request.form.get("also_keyword") == "1"

    if item_id.isdigit() and category in db.get_categories():
        db.set_item_category(int(item_id), category)
        if also_keyword and name:
            data = load_keywords()
            bucket = data["item_keywords"].setdefault(category, [])
            if name not in bucket:
                bucket.append(name)
            save_keywords(data)
            # this row is already pinned via category_override, so
            # reclassify_all() will leave it as just set and only pick up
            # the other (non-overridden) rows sharing this item name
            db.reclassify_all()

    query = {f: request.form.get(f, "") for f in SEARCH_FILTER_FIELDS if request.form.get(f)}
    anchor = f"row-{item_id}" if item_id.isdigit() else None
    url = url_for("search", **query)
    return redirect(f"{url}#{anchor}" if anchor else url)


@app.route("/export")
def export():
    month = request.args.get("month") or None
    items = db.get_items(month=month)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["日付", "店舗", "品名", "金額", "分類"])
    for it in items:
        writer.writerow([it["date"], it["store"], it["name"], it["amount"], it["category"]])
    data = output.getvalue().encode("utf-8-sig")
    name = f"classified_{month}.csv" if month else "classified_all.csv"
    return send_file(
        io.BytesIO(data),
        mimetype="text/csv",
        as_attachment=True,
        download_name=name,
    )


@app.route("/groups")
def groups():
    return render_template(
        "groups.html",
        groups=db.get_groups(),
        stores=db.get_distinct_stores(),
        store_groups=db.get_store_group_map(),
    )


@app.route("/groups/create", methods=["POST"])
def groups_create():
    name = request.form.get("name", "").strip()
    if name:
        db.create_group(name)
    return redirect(url_for("groups"))


@app.route("/groups/delete", methods=["POST"])
def groups_delete():
    group_id = request.form.get("group_id", "")
    if group_id.isdigit():
        db.delete_group(int(group_id))
    return redirect(url_for("groups"))


@app.route("/groups/assign", methods=["POST"])
def groups_assign():
    store = request.form.get("store", "")
    group_id = request.form.get("group_id", "")
    if store:
        db.assign_store_group(store, int(group_id) if group_id.isdigit() else None)
    return redirect(url_for("groups"))


@app.route("/stores/rename", methods=["POST"])
def stores_rename():
    old_name = request.form.get("old_name", "").strip()
    new_name = request.form.get("new_name", "").strip()
    if old_name and new_name and old_name != new_name:
        db.rename_store(old_name, new_name)
        db.reclassify_all()
    return redirect(url_for("groups"))


if __name__ == "__main__":
    app.run(debug=True, port=5050)
