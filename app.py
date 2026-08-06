import csv
import io
import math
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

# Fixed display order for the sidebar's group sub-menu (any group not
# listed here falls back to alphabetical, after the ones listed).
NAV_GROUP_ORDER = ["雑費", "スーパー", "公共料金", "その他", "光熱水費"]

db.init_db()


def _nav_group_sort_key(group):
    try:
        return (0, NAV_GROUP_ORDER.index(group["name"]))
    except ValueError:
        return (1, group["name"])


@app.context_processor
def inject_nav_defaults():
    # Pages that don't deal in month/year scope (search, settings) still
    # render the shared nav, which links to home/results carrying scope.
    nav_groups = sorted(db.get_groups(), key=_nav_group_sort_key)
    return {"selected_month": None, "selected_year": None, "nav_groups": nav_groups}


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


def summarize(items, store_groups, all_categories, all_group_names=None):
    store_totals = {}
    store_category = {}
    category_totals = {c: 0.0 for c in all_categories}
    group_totals = {g: 0.0 for g in (all_group_names or [])}
    group_category = {g: {c: 0.0 for c in all_categories} for g in (all_group_names or [])}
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


def build_daily_group_sections(month, year, store_groups):
    rows = db.get_daily_store_totals(month=month, year=year)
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


def build_monthly_table(all_categories, year=None):
    """Monthly trend rows. With a year selected, shows that year's months;
    otherwise defaults to the most recent 12 months of data (not full
    history), per how this is normally meant to be read.
    """
    rows = db.get_monthly_category_totals()
    months = []
    by_month = {}
    for r in rows:
        m = r["month"]
        if year and not m.startswith(year):
            continue
        if m not in by_month:
            by_month[m] = {c: 0.0 for c in all_categories}
            months.append(m)
        by_month[m][r["category"]] = r["total"]
    months.sort()
    if not year:
        months = months[-12:]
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


def build_pie_chart(category_totals, category_colors, size=220):
    """SVG pie-slice paths for the annual category breakdown, in fixed
    categorical order (never re-sorted by value, so a slice's color/position
    stays stable across periods)."""
    total = sum(v for v in category_totals.values() if v > 0)
    if total <= 0:
        return [], 0.0

    cx = cy = size / 2
    r = size / 2 - 2
    slices = []
    angle = 0.0
    for cat, amt in category_totals.items():
        if amt <= 0:
            continue
        frac = amt / total
        start, end = angle, angle + frac * 360
        angle = end
        if frac >= 0.9999:
            path = f"M {cx},{cy - r} A {r},{r} 0 1 1 {cx - 0.01},{cy - r} Z"
        else:
            large_arc = 1 if (end - start) > 180 else 0
            x1 = cx + r * math.sin(math.radians(start))
            y1 = cy - r * math.cos(math.radians(start))
            x2 = cx + r * math.sin(math.radians(end))
            y2 = cy - r * math.cos(math.radians(end))
            path = f"M {cx},{cy} L {x1:.2f},{y1:.2f} A {r:.2f},{r:.2f} 0 {large_arc} 1 {x2:.2f},{y2:.2f} Z"
        slices.append(
            {
                "category": cat,
                "amount": amt,
                "pct": frac * 100,
                "path": path,
                "color_var": category_colors[cat],
            }
        )
    return slices, total


def month_year_from_args():
    month = request.args.get("month") or None
    year = request.args.get("year") or None
    if month:
        year = None  # a specific month is more precise; ignore a stale year param
    return month, year


@app.route("/", methods=["GET"])
def home():
    if db.get_item_count() == 0:
        return redirect(url_for("data_page"))

    month, year = month_year_from_args()
    categories = db.get_categories()
    all_categories = categories + [UNCLASSIFIED]
    store_groups = db.get_store_group_map()

    monthly_table, monthly_max = build_monthly_table(all_categories, year=year)
    items = db.get_items(month=month, year=year)
    summary = summarize(items, store_groups, all_categories)

    pie_slices, pie_total = ([], 0.0)
    if year:
        pie_slices, pie_total = build_pie_chart(
            summary["category_totals"], category_color_map(all_categories)
        )

    return render_template(
        "home.html",
        all_categories=all_categories,
        category_colors=category_color_map(all_categories),
        years=db.get_years(),
        selected_month=month,
        selected_year=year,
        selected_year_label=f"{year}年" if year else None,
        monthly_table=monthly_table,
        monthly_max=monthly_max,
        grand_total=summary["grand_total"],
        pie_slices=pie_slices,
        pie_total=pie_total,
    )


@app.route("/data", methods=["GET"])
def data_page():
    month, year = month_year_from_args()
    categories = db.get_categories()

    template_key = request.args.get("template") or None
    selected_template = db.get_template(template_key) if template_key else None

    months = db.get_months()
    month_labels = {m: format_month(m) for m in months}

    return render_template(
        "data.html",
        imports=db.get_imports(),
        item_count=db.get_item_count(),
        categories=categories,
        templates=db.get_templates(),
        selected_template=selected_template,
        months=months,
        month_labels=month_labels,
        years=db.get_years(),
        selected_month=month,
        selected_year=year,
        selected_month_label=format_month(month) if month else None,
        selected_year_label=f"{year}年" if year else None,
        manual_items=db.get_manual_items(month=month, year=year),
        today=datetime.now().strftime("%Y-%m-%d"),
    )


@app.route("/upload", methods=["POST"])
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return redirect(url_for("data_page"))
    raw = f.read()
    parsed = parse_rows(raw)
    inserted = db.insert_items(parsed, source_file=f.filename)
    db.reclassify_all()
    db.record_import(f.filename, row_count=len(parsed), new_row_count=inserted)
    return redirect(url_for("results"))


@app.route("/results")
def results():
    if db.get_item_count() == 0:
        return redirect(url_for("data_page"))

    month, year = month_year_from_args()

    store_groups = db.get_store_group_map()
    all_group_names = [g["name"] for g in db.get_groups()]
    categories = db.get_categories()
    all_categories = categories + [UNCLASSIFIED]
    items = db.get_items(month=month, year=year)
    summary = summarize(items, store_groups, all_categories, all_group_names)

    months = db.get_months()
    month_labels = {m: format_month(m) for m in months}
    years = db.get_years()

    return render_template(
        "results.html",
        categories=categories,
        all_categories=all_categories,
        category_colors=category_color_map(all_categories),
        months=months,
        month_labels=month_labels,
        years=years,
        selected_month=month,
        selected_month_label=format_month(month) if month else None,
        selected_year=year,
        selected_year_label=f"{year}年" if year else None,
        store_groups=store_groups,
        daily_group_sections=build_daily_group_sections(month, year, store_groups),
        manual_items=db.get_manual_items(month=month, year=year),
        review_items=items,
        today=datetime.now().strftime("%Y-%m-%d"),
        **summary,
    )


def results_redirect(month=None, year=None, anchor=None):
    kwargs = {}
    if month:
        kwargs["month"] = month
    elif year:
        kwargs["year"] = year
    url = url_for("results", **kwargs)
    return redirect(f"{url}#{anchor}" if anchor else url)


def manual_redirect(return_to, month=None, year=None, anchor=None):
    endpoint = "results" if return_to == "results" else "data_page"
    kwargs = {}
    if month:
        kwargs["month"] = month
    elif year:
        kwargs["year"] = year
    url = url_for(endpoint, **kwargs)
    return redirect(f"{url}#{anchor}" if anchor else url)


def search_redirect(anchor=None):
    url = url_for("search")
    return redirect(f"{url}#{anchor}" if anchor else url)


@app.route("/results/set-category", methods=["POST"])
def results_set_category():
    item_id = request.form.get("item_id", "")
    category = request.form.get("category", "").strip()
    name = request.form.get("name", "").strip()
    item_store = request.form.get("item_store", "").strip()
    also_keyword = request.form.get("also_keyword") == "1"
    month = request.form.get("month") or None
    year = request.form.get("year") or None
    if item_id.isdigit() and category in db.get_categories():
        if name or item_store:
            db.update_item(int(item_id), store=item_store or None, name=name or None)
        db.set_item_category(int(item_id), category)
        if also_keyword and name:
            data = load_keywords()
            bucket = data["item_keywords"].setdefault(category, [])
            if name not in bucket:
                bucket.append(name)
            save_keywords(data)
            db.reclassify_all()

    anchor = f"row-{item_id}" if item_id.isdigit() else "review-section"
    return results_redirect(month, year, anchor)


@app.route("/confirm", methods=["POST"])
def confirm():
    keyword = request.form.get("keyword", "").strip()
    category = request.form.get("category", "")
    if keyword and category in db.get_categories():
        data = load_keywords()
        bucket = data["item_keywords"].setdefault(category, [])
        if keyword not in bucket:
            bucket.append(keyword)
        save_keywords(data)
        db.reclassify_all()
    return search_redirect("unclassified-section")


@app.route("/items/update", methods=["POST"])
def items_update():
    item_id = request.form.get("item_id", "")
    store = request.form.get("store", "").strip()
    name = request.form.get("name", "").strip()
    if item_id.isdigit() and (store or name):
        db.update_item(int(item_id), store=store or None, name=name or None)
        db.reclassify_all()
    return search_redirect("unclassified-section")


@app.route("/items/fix-store-by-date", methods=["POST"])
def fix_store_by_date():
    date = request.form.get("date", "").strip()
    store = request.form.get("store", "").strip()
    if date and store:
        db.fix_blank_store_by_date(date, store)
        db.reclassify_all()
    return search_redirect("blank-store-section")


@app.route("/manual", methods=["POST"])
def manual():
    date = request.form.get("date", "").strip().replace("-", "/")
    store = request.form.get("store", "").strip()
    amount = request.form.get("amount", "").strip()
    category = request.form.get("category", "").strip()
    memo = request.form.get("memo", "").strip()
    month = request.form.get("month") or None
    year = request.form.get("year") or None

    if date and store and category in db.get_categories():
        try:
            amount_v = float(amount)
        except ValueError:
            amount_v = None
        if amount_v is not None:
            db.insert_manual_entry(date, store, amount_v, category, memo)

    return manual_redirect("data", month, year, "manual-section")


@app.route("/manual/templates/create", methods=["POST"])
def manual_templates_create():
    store = request.form.get("store", "").strip()
    amount = request.form.get("amount", "").strip()
    category = request.form.get("category", "").strip()
    memo = request.form.get("memo", "").strip()
    month = request.form.get("month") or None
    year = request.form.get("year") or None
    return_to = request.form.get("return_to", "data")

    if store and category in db.get_categories():
        try:
            amount_v = float(amount) if amount else None
        except ValueError:
            amount_v = None
        db.save_template(store, category, amount_v, memo)

    return manual_redirect(return_to, month, year, "manual-section")


@app.route("/manual/templates/delete", methods=["POST"])
def manual_templates_delete():
    store = request.form.get("store", "").strip()
    month = request.form.get("month") or None
    year = request.form.get("year") or None
    if store:
        db.delete_template(store)
    return manual_redirect("data", month, year, "manual-section")


@app.route("/manual/update", methods=["POST"])
def manual_update():
    item_id = request.form.get("item_id", "")
    date = request.form.get("date", "").strip().replace("-", "/")
    store = request.form.get("store", "").strip()
    amount = request.form.get("amount", "").strip()
    category = request.form.get("category", "").strip()
    memo = request.form.get("memo", "").strip()
    month = request.form.get("month") or None
    year = request.form.get("year") or None
    return_to = request.form.get("return_to", "data")

    if item_id.isdigit() and date and store and category in db.get_categories():
        try:
            amount_v = float(amount)
        except ValueError:
            amount_v = None
        if amount_v is not None:
            db.update_manual_entry(int(item_id), date, store, amount_v, category, memo)

    return manual_redirect(return_to, month, year, "manual-section")


@app.route("/manual/delete", methods=["POST"])
def manual_delete():
    item_id = request.form.get("item_id", "")
    month = request.form.get("month") or None
    year = request.form.get("year") or None
    return_to = request.form.get("return_to", "data")
    if item_id.isdigit():
        db.delete_manual_item(int(item_id))
    return manual_redirect(return_to, month, year, "manual-section")


@app.route("/categories/create", methods=["POST"])
def categories_create():
    name = request.form.get("name", "").strip()
    if name:
        db.add_category(name)
    return redirect(url_for("groups"))


@app.route("/categories/delete", methods=["POST"])
def categories_delete():
    name = request.form.get("name", "").strip()
    if name:
        db.delete_category(name)
    return redirect(url_for("groups"))


SEARCH_FILTER_FIELDS = ("q", "date", "store", "filter_category")


def normalize_date_filter(date_str):
    """Zero-pad month/day so "2026/5" prefix-matches dates stored as
    "2026/05/03" the same way "2026/05" already does.
    """
    parts = date_str.split("/")
    padded = [parts[0]] + [p.zfill(2) if p.isdigit() else p for p in parts[1:]]
    return "/".join(padded)


@app.route("/search")
def search():
    keyword = request.args.get("q", "").strip()
    date = request.args.get("date", "").strip()
    store = request.args.get("store", "").strip()
    filter_category = request.args.get("filter_category", "").strip()
    has_query = bool(keyword or date or store or filter_category)
    list_month = request.args.get("list_month") or None

    results = (
        db.search_items(keyword=keyword, date=normalize_date_filter(date), store=store, category=filter_category)
        if has_query
        else []
    )

    unclassified = [
        it for it in db.get_unclassified_items()
        if not is_adjustment(it["name"], it["raw_category"])
    ]
    blank_store_items = db.get_blank_store_items()
    blank_store_counts_by_date = {}
    for it in blank_store_items:
        blank_store_counts_by_date[it["date"]] = blank_store_counts_by_date.get(it["date"], 0) + 1

    months = db.get_months()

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
        unclassified=unclassified,
        blank_store_items=blank_store_items,
        blank_store_counts_by_date=blank_store_counts_by_date,
        months=months,
        month_labels={m: format_month(m) for m in months},
        list_month=list_month,
        list_month_label=format_month(list_month) if list_month else None,
        list_items=db.get_items(month=list_month) if list_month else [],
    )


@app.route("/search/set-category", methods=["POST"])
def search_set_category():
    item_id = request.form.get("item_id", "")
    category = request.form.get("category", "").strip()
    name = request.form.get("name", "").strip()
    item_store = request.form.get("item_store", "").strip()
    amount = request.form.get("amount", "").strip()
    also_keyword = request.form.get("also_keyword") == "1"
    list_month = request.form.get("list_month") or None
    amount_v = None
    if amount:
        try:
            amount_v = float(amount)
        except ValueError:
            amount_v = None
    if item_id.isdigit() and category in db.get_categories():
        if name or amount_v is not None or item_store:
            db.update_item(int(item_id), store=item_store or None, name=name or None, amount=amount_v)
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
    if list_month:
        query["list_month"] = list_month
        anchor = f"list-row-{item_id}" if item_id.isdigit() else "month-list-section"
    else:
        anchor = f"row-{item_id}" if item_id.isdigit() else None
    url = url_for("search", **query)
    return redirect(f"{url}#{anchor}" if anchor else url)


@app.route("/export")
def export():
    month = request.args.get("month") or None
    year = request.args.get("year") or None
    items = db.get_items(month=month, year=year)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["日付", "店舗", "品名", "金額", "分類"])
    for it in items:
        writer.writerow([it["date"], it["store"], it["name"], it["amount"], it["category"]])
    data = output.getvalue().encode("utf-8-sig")
    name = f"classified_{month}.csv" if month else (f"classified_{year}.csv" if year else "classified_all.csv")
    return send_file(
        io.BytesIO(data),
        mimetype="text/csv",
        as_attachment=True,
        download_name=name,
    )


@app.route("/settings")
def groups():
    return render_template(
        "groups.html",
        groups=db.get_groups(),
        stores=db.get_distinct_stores(),
        store_groups=db.get_store_group_map(),
        categories=db.get_categories(),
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
