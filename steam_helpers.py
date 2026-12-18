import ast
import csv
import html
import json
import math
import os
import re
import sqlite3
import urllib.parse
import urllib.request
import pandas as pd
import streamlit as st

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STEAM_TAGS_CSV = os.path.join(BASE_DIR, "game_data/steam_tags.csv")

# 單一來源：genre_id -> (繁中簡稱, 英文名)
# 71~74 已依 SteamDB 實際編號修正
GENRE_LABELS: dict[int, tuple[str, str]] = {
    1: ("動作", "Action"),
    2: ("策略", "Strategy"),
    3: ("角色扮演", "RPG"),
    4: ("休閒", "Casual"),
    9: ("競速", "Racing"),
    18: ("運動", "Sports"),
    23: ("獨立", "Indie"),
    25: ("冒險", "Adventure"),
    28: ("模擬", "Simulation"),
    29: ("大型多人線上", "MMO"),
    37: ("免費遊玩", "Free to Play"),
    50: ("會計", "Accounting"),
    51: ("動畫製作", "Animation & Modeling"),
    52: ("音訊製作", "Audio Production"),
    53: ("設計與插畫", "Design & Illustration"),
    54: ("教育", "Education"),
    55: ("照片編輯", "Photo Editing"),
    56: ("軟體培訓", "Software Training"),
    57: ("實用工具", "Utilities"),
    58: ("影片製作", "Video Production"),
    59: ("網頁出版", "Web Publishing"),
    60: ("遊戲開發", "Game Development"),
    70: ("搶先體驗", "Early Access"),
    71: ("色情內容", "Sexual Content"),
    72: ("裸露", "Nudity"),
    73: ("暴力", "Violent"),
    74: ("血腥", "Gore"),
}

# 單一來源：lang_code -> (純中文名, 比較抽屜顯示名稱)
LANGUAGE_LABELS: dict[str, tuple[str, str]] = {
    "english": ("英文", "🇺🇸 美國 / 英語 (English)"),
    "tchinese": ("繁體中文", "🇹🇼 台灣 / 繁體中文 (T-Chinese)"),
    "schinese": ("簡體中文", "🇨🇳 中國 / 簡體中文 (S-Chinese)"),
    "japanese": ("日文", "🇯🇵 日本 / 日語 (Japanese)"),
    "koreana": ("韓文", "🇰🇷 韓國 / 韓語 (Korean)"),
    "french": ("法文", "🇫🇷 法國 / 法語 (French)"),
    "german": ("德文", "🇩🇪 德國 / 德語 (German)"),
    "spanish": ("西班牙文", "🇪🇸 西班牙 / 西班牙語 (Spanish)"),
    "latam": ("拉丁美洲西班牙文", "🇲🇽 拉丁美洲 / 拉美西語 (Latam)"),
    "brazilian": ("巴西葡萄牙文", "🇧🇷 巴西 / 巴西葡語 (Brazilian)"),
    "portuguese": ("葡萄牙文", "🇵🇹 葡萄牙 / 葡萄牙語 (Portuguese)"),
    "russian": ("俄文", "🇷🇺 俄羅斯 / 俄語 (Russian)"),
    "italian": ("義大利文", "🇮🇹 義大利 / 義大利語 (Italian)"),
    "polish": ("波蘭文", "🇵🇱 波蘭 / 波蘭語 (Polish)"),
    "turkish": ("土耳其文", "🇹🇷 土耳其 / 土耳其語 (Turkish)"),
    "thai": ("泰文", "🇹🇭 泰國 / 泰語 (Thai)"),
    "vietnamese": ("越南文", "🇻🇳 越南 / 越南語 (Vietnamese)"),
    "indonesian": ("印尼文", "🇮🇩 印尼 / 印尼語 (Indonesian)"),
    "ukrainian": ("烏克蘭文", "🇺🇦 烏克蘭 / 烏克蘭語 (Ukrainian)"),
    "dutch": ("荷蘭文", "🇳🇱 荷蘭 / 荷蘭語 (Dutch)"),
    "swedish": ("瑞典文", "🇸🇪 瑞典 / 瑞典語 (Swedish)"),
    "danish": ("丹麥文", "🇩🇰 丹麥 / 丹麥語 (Danish)"),
    "norwegian": ("挪威文", "🇳🇴 挪威 / 挪威語 (Norwegian)"),
    "finnish": ("芬蘭文", "🇫🇮 芬蘭 / 芬蘭語 (Finnish)"),
    "czech": ("捷克文", "🇨🇿 捷克 / 捷克語 (Czech)"),
    "hungarian": ("匈牙利文", "🇭🇺 匈牙利 / 匈牙利語 (Hungarian)"),
    "romanian": ("羅馬尼亞文", "🇷🇴 羅馬尼亞 / 羅馬尼亞語 (Romanian)"),
    "bulgarian": ("保加利亞文", "🇧🇬 保加利亞 / 保加利亞語 (Bulgarian)"),
    "greek": ("希臘文", "🇬🇷 希臘 / 希臘語 (Greek)"),
    "arabic": ("阿拉伯文", "🇸🇦 阿拉伯語 (Arabic)"),
}

TAG_ZH_MAP: dict[int, str] = {}
TAG_LABELS: dict[int, str] = {}


def normalize_lang_code(code: str) -> str:
    s = str(code).strip().lower()
    return "koreana" if s == "korean" else s


def load_steam_tags_csv(csv_path: str = STEAM_TAGS_CSV) -> tuple[dict[int, str], dict[int, str]]:
    zh_map: dict[int, str] = {}
    display_map: dict[int, str] = {}
    if not os.path.exists(csv_path):
        return zh_map, display_map
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                raw_id = str(row.get("tag_id") or "").strip()
                if not raw_id.isdigit():
                    continue
                tid = int(raw_id)
                zh = str(row.get("name_zh") or "").strip()
                en = str(row.get("name_en") or "").strip()
                if zh or en:
                    zh_map[tid] = zh or en
                    display_map[tid] = f"{zh} ({en})" if (zh and en and zh != en) else (zh or en)
    except Exception:
        pass
    return zh_map, display_map


def refresh_steam_tags_csv(csv_path: str = STEAM_TAGS_CSV, timeout: int = 12) -> int:
    """使用內建 urllib 抓取官方繁中與英文標籤並原子寫入 steam_tags.csv"""
    def _fetch_lang(lang: str) -> dict[int, str]:
        url = f"https://store.steampowered.com/tagdata/populartags/{lang}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            items = json.loads(r.read().decode("utf-8"))
        return {
            int(item["tagid"]): str(item["name"]).strip()
            for item in items
            if str(item.get("tagid", "")).isdigit() and str(item.get("name") or "").strip()
        }

    try:
        zh_raw = _fetch_lang("tchinese")
        en_raw = _fetch_lang("english")
        all_ids = sorted(set(zh_raw) | set(en_raw))
        if not all_ids:
            return 0

        merged = [
            {"tag_id": tid, "name_zh": zh_raw.get(tid) or en_raw.get(tid, ""), "name_en": en_raw.get(tid, "")}
            for tid in all_ids
        ]
        tmp_path = f"{csv_path}.tmp"
        with open(tmp_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=["tag_id", "name_zh", "name_en"])
            writer.writeheader()
            writer.writerows(merged)
        os.replace(tmp_path, csv_path)

        zh_map, display_map = load_steam_tags_csv(csv_path)
        TAG_ZH_MAP.update(zh_map)
        TAG_LABELS.update(display_map)
        return len(merged)
    except Exception:
        return 0


def _init_tag_labels() -> None:
    zh_map, display_map = load_steam_tags_csv(STEAM_TAGS_CSV)
    if display_map:
        TAG_ZH_MAP.update(zh_map)
        TAG_LABELS.update(display_map)
    else:
        refresh_steam_tags_csv(STEAM_TAGS_CSV, timeout=10)


_init_tag_labels()


def format_genre_zh(genre_id: int) -> str:
    gid = int(genre_id)
    entry = GENRE_LABELS.get(gid)
    return entry[0] if entry else f"類型 #{gid}"


def format_genre_label(genre_id: int) -> str:
    gid = int(genre_id)
    entry = GENRE_LABELS.get(gid)
    return f"{entry[0]} ({entry[1]}) [#{gid}]" if entry else f"類型 #{gid}"


def format_lang_zh(lang_code: str) -> str:
    code = normalize_lang_code(lang_code)
    entry = LANGUAGE_LABELS.get(code)
    return entry[0] if entry else str(lang_code).title()


def format_country_label(lang_code: str) -> str:
    code = normalize_lang_code(lang_code)
    entry = LANGUAGE_LABELS.get(code)
    return entry[1] if entry else f"🌐 {code}"


def format_tag_label(tag_id: int) -> str:
    tid = int(tag_id)
    name = TAG_LABELS.get(tid)
    return f"{name} [#{tid}]" if name else f"標籤 #{tid}"


def get_db_signature(db_file: str) -> tuple[float, int]:
    try:
        st_res = os.stat(db_file)
        return (st_res.st_mtime, st_res.st_size)
    except OSError:
        return (0.0, 0)


@st.cache_data(show_spinner=False)
def load_games_df(db_file: str, db_sig: tuple[float, int]) -> pd.DataFrame:
    """全專案唯一一份遊戲資料表快取"""
    conn = sqlite3.connect(db_file)
    try:
        df = pd.read_sql_query("""
            SELECT appid, name, en_name, zh_name, positive, negative,
                   price_usd, ccu, score_rank, release_date,
                   store_tags, genres, languages
            FROM steam_games
        """, conn)
    finally:
        conn.close()

    df["total_reviews"] = df["positive"] + df["negative"]
    df["pos_rate"] = (
        (df["positive"] / df["total_reviews"].replace(0, pd.NA) * 100)
        .fillna(0)
        .round(1)
    )
    return df


def format_price(price) -> str:
    if pd.isna(price):
        return "價格未知"
    if float(price) == 0:
        return "免費遊玩"
    return f"${float(price):.2f} USD"


def parse_json_list(raw_val) -> list:
    if raw_val is None or (isinstance(raw_val, float) and math.isnan(raw_val)):
        return []
    if isinstance(raw_val, list):
        return raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return []
        try:
            res = json.loads(s)
            return res if isinstance(res, list) else []
        except Exception:
            try:
                res = ast.literal_eval(s)
                return res if isinstance(res, list) else []
            except Exception:
                return []
    return []


def clean_html_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"</p>|</div>|</li>|</h[1-6]>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<li[^>]*>", "• ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_header_urls(appids: tuple[int, ...] | list[int]) -> dict[int, str]:
    fallback = {
        int(aid): f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{int(aid)}/header.jpg"
        for aid in appids
    }
    if not appids:
        return fallback

    payload = json.dumps({
        "ids": [{"appid": int(aid)} for aid in appids],
        "context": {"country_code": "US"},
        "data_request": {"include_assets": True},
    })
    url = (
        "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?"
        + urllib.parse.urlencode({"input_json": payload})
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            res = json.loads(r.read().decode("utf-8"))
        for item in (res.get("response") or {}).get("store_items") or []:
            aid = item.get("appid")
            assets = item.get("assets") or {}
            fmt = assets.get("asset_url_format") or f"steam/apps/{aid}/${{FILENAME}}"
            filename = assets.get("header") or assets.get("main_capsule") or assets.get("small_capsule")
            if aid and filename:
                fallback[int(aid)] = f"https://shared.fastly.steamstatic.com/store_item_assets/{fmt.replace('${FILENAME}', filename)}"
    except Exception:
        pass
    return fallback


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_game_detail_api(appid: int) -> dict:
    result = {
        "header_image": f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg",
        "short_description": "",
        "about_the_game": "",
        "developers": [],
        "publishers": [],
        "api_genres": [],
        "screenshots": [],
        "price_text": None,
        "discount_percent": 0,
    }
    for lang in ("tchinese", "english"):
        url = f"https://store.steampowered.com/api/appdetails?appids={int(appid)}&l={lang}&cc=tw"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = json.loads(r.read().decode("utf-8"))
            entry = raw.get(str(appid)) or {}
            if not entry.get("success"):
                continue

            info = entry.get("data") or {}
            if info.get("header_image"):
                result["header_image"] = info["header_image"]
            if not result["developers"]:
                result["developers"] = info.get("developers") or []
            if not result["publishers"]:
                result["publishers"] = info.get("publishers") or []
            if not result["api_genres"]:
                result["api_genres"] = [g.get("description") for g in (info.get("genres") or []) if g.get("description")]
            if not result["screenshots"]:
                result["screenshots"] = [
                    s.get("path_thumbnail") or s.get("path_full")
                    for s in (info.get("screenshots") or [])[:4]
                    if s.get("path_thumbnail") or s.get("path_full")
                ]
            if result["price_text"] is None:
                if info.get("is_free"):
                    result["price_text"] = "免費遊玩"
                elif isinstance(info.get("price_overview"), dict):
                    po = info["price_overview"]
                    final_fmt = (po.get("final_formatted") or "").strip()
                    if final_fmt:
                        result["price_text"] = final_fmt
                        result["discount_percent"] = int(po.get("discount_percent") or 0)

            short_desc = clean_html_text(info.get("short_description") or "")
            about_desc = clean_html_text(info.get("about_the_game") or info.get("detailed_description") or "")
            if short_desc and not result["short_description"]:
                result["short_description"] = short_desc
            if about_desc and not result["about_the_game"]:
                result["about_the_game"] = about_desc
            if result["short_description"]:
                break
        except Exception:
            continue
    return result
