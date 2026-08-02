import json
import os

KEYWORDS_PATH = os.path.join(os.path.dirname(__file__), "keywords.json")

CATEGORIES = ["食費", "雑費", "介護費"]

DEFAULT_KEYWORDS = {
    "store_defaults": {
        "DCM": "雑費",
        "コメリ": "雑費",
        "ダイソー": "雑費",
        "ヤマダ電機": "雑費",
        "業務スーパー": "食費",
        "西友": "食費",
        "長野県Ａ・コープ": "食費",
        "Ａ・コープ": "食費",
        "セブンイレブン": "食費",
    },
    "item_keywords": {
        "食費": [
            "パン", "米", "麺", "弁当", "惣菜", "野菜", "肉", "魚", "卵", "タマゴ", "たまご",
            "乳", "ヨーグルト", "チーズ", "バター", "飲料", "ジュース", "お茶", "茶", "コーヒー",
            "紅茶", "水", "ビール", "酒", "菓子", "チョコ", "スナック", "アイス", "冷凍食品",
            "缶詰", "調味料", "醤油", "味噌", "油", "砂糖", "塩", "カレー", "スープ", "ソース",
            "漬物", "ハム", "ウインナー", "ベーコン", "豆腐", "納豆", "キムチ", "うどん", "そば",
            "ラーメン", "パスタ", "デザート", "フルーツ", "りんご", "バナナ", "いちご", "トマト",
            "きゅうり", "たまねぎ", "じゃがいも", "にんじん", "キャベツ", "もやし", "サラダ",
            "おにぎり", "スイーツ", "プリン", "ゼリー", "クッキー", "ケーキ", "ドーナツ", "牛乳",
            "アクエリアス", "炭酸", "コーラ", "ふりかけ", "のり", "昆布", "めんつゆ", "だし",
            "ミルク", "栄養", "サプリ", "スパム", "缶詰",
        ],
        "雑費": [
            "ティッシュ", "トイレットペーパー", "洗剤", "シャンプー", "リンス", "ボディソープ",
            "石鹸", "歯ブラシ", "歯磨き", "タオル", "電池", "文具", "ペン", "ノート", "掃除",
            "ゴミ袋", "マスク", "棚", "照明", "家具", "工具", "ラップ", "アルミホイル", "スポンジ",
            "キッチンペーパー", "洗濯", "柔軟剤", "消臭", "芳香剤", "電球", "コード", "充電",
            "コンセント", "収納", "カイロ", "靴下", "下着", "日用品", "ハンガー", "カーテン", "雑貨",
        ],
        "介護費": [
            "オムツ", "おむつ", "介護", "リハビリ", "パッド", "杖", "車椅子", "車いす",
            "ポータブルトイレ", "デイサービス", "訪問看護", "ケアマネ", "尿とり", "床ずれ",
            "介護用品", "歩行器", "手すり", "入浴介助", "ヘルパー",
        ],
    },
}


def load_keywords():
    if os.path.exists(KEYWORDS_PATH):
        with open(KEYWORDS_PATH, encoding="utf-8") as f:
            return json.load(f)
    save_keywords(DEFAULT_KEYWORDS)
    return json.loads(json.dumps(DEFAULT_KEYWORDS))


def save_keywords(data):
    with open(KEYWORDS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def is_discount(item_name, raw_category):
    if raw_category == "値引等":
        return True
    return any(w in item_name for w in ("割引", "値引"))


def is_tax_line(item_name, raw_category):
    return any(w in item_name for w in ("外税", "内税", "消費税"))


def is_adjustment(item_name, raw_category):
    """割引/値引 or 外税/内税/消費税 lines: not a product in their own right,
    so they inherit the category of the item they adjust rather than being
    classified (or surfaced for classification) on their own."""
    return is_discount(item_name, raw_category) or is_tax_line(item_name, raw_category)


def classify_item(item_name, raw_category, store_key, keywords=None):
    keywords = keywords or load_keywords()

    if raw_category == "食費":
        return "食費"
    if raw_category == "日用品":
        return "雑費"

    # Longest matching keyword wins, not first-category-wins, so a specific
    # keyword (e.g. a full product name added via a manual correction)
    # takes priority over an unrelated generic substring match (e.g. "パン"
    # inside "...パンツ...").
    best_match = None  # (keyword_length, category)
    for cat, words in keywords["item_keywords"].items():
        for w in words:
            if w and w in item_name:
                if best_match is None or len(w) > best_match[0]:
                    best_match = (len(w), cat)
    if best_match:
        return best_match[1]

    for store_name, cat in keywords["store_defaults"].items():
        if store_name in store_key:
            return cat

    return "未分類"
