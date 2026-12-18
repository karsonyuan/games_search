import json
import math
import os
import sqlite3
import numpy as np
import pandas as pd
import streamlit as st
from steam_helpers import (
    get_db_signature,
    load_games_df,
    normalize_lang_code,
    parse_json_list,
)

# 使用絕對路徑，確保無論從哪個資料夾啟動 Streamlit 都能穩定讀寫同一份檔案
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PREFS_FILE = os.path.join(BASE_DIR, "game_data/sim_user_prefs.json")

DEFAULT_SIM_WEIGHTS = {
    "use_tags": True,
    "w_tags": 0.65,
    "use_genres": True,
    "w_genres": 0.35,
    "use_score": True,
    "w_score": 0.15,
    "use_languages": False,
    "w_languages": 0.15,
    "use_price": False,
    "w_price": 0.15,
    "use_reviews": True,
    "w_reviews": 0.15,
}

# 預設勾選語言：美語、繁體中文、簡體中文
DEFAULT_SELECTED_LANGS = ["english", "tchinese", "schinese"]

# =====================================================================
# ★ Tag 讀取上限設定處（目前設為 10，想改讀取數量直接改 MAX_STORE_TAGS）
# =====================================================================
MAX_STORE_TAGS = 10
TAG_RANK_DECAY = (1.00, 0.94, 0.88, 0.80, 0.72, 0.64, 0.56, 0.49, 0.42, 0.36)

# 多款遊戲比較時的「共識疊加係數」：若所有選取遊戲都有「動作」，其比重最高提升至 1.60 倍
CONSENSUS_BETA = 0.60

# Steam 商店標籤 (store_tags) 與遊戲類型 (genres) 的同義對應（跨欄位同時命中時觸發協同提升）
TAG_TO_GENRE_SYNONYM: dict[int, int] = {
    19: 1,     # 動作 Action
    21: 25,    # 冒險 Adventure
    122: 3,    # 角色扮演 RPG
    9: 2,      # 策略 Strategy
    599: 28,   # 模擬 Simulation
    597: 4,    # 休閒 Casual
    699: 9,    # 競速 Racing
    701: 18,   # 運動 Sports
    492: 23,   # 獨立 Indie
    128: 29,   # 大型多人線上 Massively Multiplayer
    113: 37,   # 免費遊玩 Free to Play
    493: 70,   # 搶先體驗 Early Access
}


def get_default_sim_prefs() -> dict:
    """回傳完整的預設設定字典（包含所有勾選項目與比重數字）"""
    defaults = dict(DEFAULT_SIM_WEIGHTS)
    defaults["filter_langs"] = list(DEFAULT_SELECTED_LANGS)
    defaults["lang_match_all"] = False
    defaults["scope_tags"] = []
    defaults["scope_genres"] = []
    return defaults


def load_saved_sim_prefs(prefs_file: str = PREFS_FILE) -> dict:
    """讀取上次儲存的所有勾選項目與比重數字，若無檔案則回傳預設值"""
    merged = get_default_sim_prefs()
    try:
        if os.path.exists(prefs_file):
            with open(prefs_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, default_v in DEFAULT_SIM_WEIGHTS.items():
                    if k in data:
                        if isinstance(default_v, bool):
                            merged[k] = bool(data[k])
                        else:
                            val = float(data[k])
                            merged[k] = max(0.0, min(5.0, round(val, 2)))
                if "filter_langs" in data and isinstance(data["filter_langs"], list):
                    merged["filter_langs"] = [
                        code
                        for x in data["filter_langs"]
                        if (code := normalize_lang_code(x))
                    ]
                if "lang_match_all" in data:
                    merged["lang_match_all"] = bool(data["lang_match_all"])
                if "scope_tags" in data and isinstance(data["scope_tags"], list):
                    merged["scope_tags"] = [int(x) for x in data["scope_tags"] if str(x).isdigit()]
                if "scope_genres" in data and isinstance(data["scope_genres"], list):
                    merged["scope_genres"] = [int(x) for x in data["scope_genres"] if str(x).isdigit()]
    except Exception:
        pass
    return merged


def save_sim_prefs(prefs: dict, prefs_file: str = PREFS_FILE) -> None:
    """將所有勾選狀態與比重數字原子寫入本地 JSON，下次比較自動沿用，除非手動重置"""
    clean = {}
    for k, default_v in DEFAULT_SIM_WEIGHTS.items():
        v = prefs.get(k, default_v)
        if isinstance(default_v, bool):
            clean[k] = bool(v)
        else:
            clean[k] = max(0.0, min(5.0, round(float(v), 2)))

    clean["filter_langs"] = [
        code
        for x in (prefs.get("filter_langs") or [])
        if (code := normalize_lang_code(x))
    ]
    clean["lang_match_all"] = bool(prefs.get("lang_match_all", False))
    clean["scope_tags"] = [int(x) for x in (prefs.get("scope_tags") or []) if str(x).isdigit()]
    clean["scope_genres"] = [int(x) for x in (prefs.get("scope_genres") or []) if str(x).isdigit()]

    try:
        tmp_path = f"{prefs_file}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, prefs_file)
    except Exception:
        pass


@st.cache_data(show_spinner=False)
def _load_similarity_features_cached(
    db_file: str,
    db_sig: tuple[float, int],
    max_tags: int = MAX_STORE_TAGS,
) -> dict[int, tuple[dict[int, float], float, dict[int, float], float, frozenset[str]]]:
    """
    高速預計算全庫特徵並快取（讀取前 MAX_STORE_TAGS 個核心標籤 + 位置權重衰減 + IDF）：
      feature_map[appid] = (t_weights, t_sum, g_weights, g_sum, langs_set)
    """
    conn = sqlite3.connect(db_file, timeout=30)
    try:
        rows = conn.execute(
            "SELECT appid, store_tags, genres, languages FROM steam_games;"
        ).fetchall()
    finally:
        conn.close()

    parsed_rows = []
    tag_df: dict[int, int] = {}
    genre_df: dict[int, int] = {}

    for appid, raw_tags, raw_genres, raw_langs in rows:
        tags_list = [int(x) for x in parse_json_list(raw_tags) if str(x).isdigit()][:max_tags]
        genres_list = [int(x) for x in parse_json_list(raw_genres) if str(x).isdigit()]
        langs_set = frozenset(
            code
            for x in parse_json_list(raw_langs)
            if (code := normalize_lang_code(x))
        )

        for t in set(tags_list):
            tag_df[t] = tag_df.get(t, 0) + 1
        for g in set(genres_list):
            genre_df[g] = genre_df.get(g, 0) + 1

        parsed_rows.append((int(appid), tags_list, genres_list, langs_set))

    total_docs = max(len(parsed_rows), 1)
    tag_idf = {
        t: 1.0 + 0.72 * math.log((total_docs + 1.0) / (cnt + 1.0))
        for t, cnt in tag_df.items()
    }
    genre_idf = {
        g: 1.0 + 0.55 * math.log((total_docs + 1.0) / (cnt + 1.0))
        for g, cnt in genre_df.items()
    }

    feature_map: dict[int, tuple[dict[int, float], float, dict[int, float], float, frozenset[str]]] = {}
    for appid, tags_list, genres_list, langs_set in parsed_rows:
        t_weights: dict[int, float] = {}
        for idx, t in enumerate(tags_list):
            rank_w = (
                TAG_RANK_DECAY[idx]
                if idx < len(TAG_RANK_DECAY)
                else max(0.25, 0.36 - 0.03 * (idx - len(TAG_RANK_DECAY) + 1))
            )
            w = rank_w * tag_idf.get(t, 1.0)
            if w > t_weights.get(t, 0.0):
                t_weights[t] = w
        t_sum = float(sum(t_weights.values()))

        g_weights: dict[int, float] = {g: genre_idf.get(g, 1.0) for g in genres_list}
        g_sum = float(sum(g_weights.values()))

        feature_map[appid] = (t_weights, t_sum, g_weights, g_sum, langs_set)

    return feature_map


def load_similarity_features(db_file: str):
    return _load_similarity_features_cached(db_file, get_db_signature(db_file), MAX_STORE_TAGS)


def get_target_selectable_options(
    db_file: str,
    target_appids: list[int],
) -> tuple[list[int], list[int], list[str]]:
    """
    嚴格只取出「目前所選遊戲裡面實際擁有的」Tag ID（前 MAX_STORE_TAGS 標籤）、Genre ID 與支援語言：
    - 若未選任何遊戲，全部回傳空清單（無可選項目）。
    """
    if not target_appids:
        return [], [], []

    feature_map = load_similarity_features(db_file)
    empty_feat = ({}, 0.0, {}, 0.0, frozenset())

    t_counts: dict[int, int] = {}
    g_counts: dict[int, int] = {}
    l_counts: dict[str, int] = {}

    for aid in target_appids:
        tm, _, gm, _, lset = feature_map.get(int(aid), empty_feat)
        for t in tm:
            t_counts[t] = t_counts.get(t, 0) + 1
        for g in gm:
            g_counts[g] = g_counts.get(g, 0) + 1
        for lc in lset:
            l_counts[lc] = l_counts.get(lc, 0) + 1

    sorted_t = sorted(t_counts.keys(), key=lambda x: (-t_counts[x], x))
    sorted_g = sorted(g_counts.keys(), key=lambda x: (-g_counts[x], x))
    sorted_l = sorted(
        l_counts.keys(),
        key=lambda c: (
            0 if c in DEFAULT_SELECTED_LANGS else 1,
            -l_counts[c],
            c,
        ),
    )
    return sorted_t, sorted_g, sorted_l


def _weighted_jaccard_fast(
    map_a: dict[int, float],
    sum_a: float,
    map_b: dict[int, float],
    sum_b: float,
) -> float:
    if sum_a <= 0.0 or sum_b <= 0.0:
        return 0.0
    inter_sum = 0.0
    for k, va in map_a.items():
        vb = map_b.get(k)
        if vb is not None:
            inter_sum += va if va < vb else vb
    if inter_sum <= 0.0:
        return 0.0
    union_sum = sum_a + sum_b - inter_sum
    return (inter_sum / union_sum) if union_sum > 0.0 else 0.0


def _cross_field_synergy(
    t_tags: dict[int, float],
    t_genres: dict[int, float],
    c_tags: dict[int, float],
    c_genres: dict[int, float],
) -> float:
    if not t_tags or not t_genres or not c_tags or not c_genres:
        return 0.0

    matched_pairs = 0
    total_target_pairs = 0
    for tid, gid in TAG_TO_GENRE_SYNONYM.items():
        if tid in t_tags and gid in t_genres:
            total_target_pairs += 1
            if tid in c_tags and gid in c_genres:
                matched_pairs += 1

    if total_target_pairs == 0 or matched_pairs == 0:
        return 0.0
    return matched_pairs / total_target_pairs


def _language_coverage_sim(target_langs: frozenset[str], cand_langs: frozenset[str]) -> float:
    if not target_langs or not cand_langs:
        return 0.0
    inter_len = len(target_langs & cand_langs)
    if inter_len == 0:
        return 0.0
    recall = inter_len / len(target_langs)
    jaccard = inter_len / len(target_langs | cand_langs)
    return 0.75 * recall + 0.25 * jaccard


def _price_sim_vec(target_price: float | None, prices: np.ndarray) -> np.ndarray:
    if target_price is None or (isinstance(target_price, float) and math.isnan(target_price)):
        return np.zeros(len(prices), dtype=np.float64)

    pt = float(target_price)
    valid = ~np.isnan(prices)
    out = np.zeros(len(prices), dtype=np.float64)
    if not np.any(valid):
        return out

    p_valid = prices[valid]
    if pt == 0.0:
        out[valid] = np.where(p_valid == 0.0, 1.0, np.maximum(0.0, 1.0 - p_valid / 15.0))
    else:
        denom = np.maximum(np.maximum(pt, p_valid), 15.0)
        out[valid] = np.maximum(0.0, 1.0 - np.abs(pt - p_valid) / denom)
    return out


def _review_sim_vec(t_pos: int, t_neg: int, pos_arr: np.ndarray, neg_arr: np.ndarray) -> np.ndarray:
    t_tot = int(t_pos) + int(t_neg)
    n = len(pos_arr)
    out = np.zeros(n, dtype=np.float64)
    if t_tot <= 0:
        return out

    c_tot = pos_arr + neg_arr
    valid = c_tot > 0
    if not np.any(valid):
        return out

    t_rate = t_pos / t_tot
    c_rate = pos_arr[valid] / c_tot[valid]
    rate_s = 1.0 - np.abs(t_rate - c_rate)
    vol_s = 1.0 - np.minimum(1.0, np.abs(math.log10(t_tot + 1) - np.log10(c_tot[valid] + 1)) / 5.0)
    out[valid] = 0.7 * rate_s + 0.3 * vol_s
    return out


@st.cache_data(show_spinner=False)
def _compute_similar_cached(
    db_file: str,
    db_sig: tuple[float, int],
    max_tags: int,
    target_tuple: tuple[int, ...],
    weights_items: tuple[tuple[str, object], ...],
    filter_langs: tuple[str, ...],
    lang_match_all: bool,
    scope_tags: tuple[int, ...],
    scope_genres: tuple[int, ...],
) -> pd.DataFrame:
    df = load_games_df(db_file, db_sig)
    weights = dict(weights_items)
    target_set = set(target_tuple)

    targets_df = df[df["appid"].isin(target_set)]
    if targets_df.empty:
        return df.iloc[0:0].copy()

    candidates = df[~df["appid"].isin(target_set)].copy().reset_index(drop=True)
    if candidates.empty:
        return candidates

    feature_map = _load_similarity_features_cached(db_file, db_sig, max_tags)
    empty_feat = ({}, 0.0, {}, 0.0, frozenset())

    if filter_langs:
        req_lang_set = frozenset(filter_langs)
        if lang_match_all:
            keep_mask = [
                req_lang_set.issubset(feature_map.get(int(aid), empty_feat)[4])
                for aid in candidates["appid"].tolist()
            ]
        else:
            keep_mask = [
                bool(req_lang_set & feature_map.get(int(aid), empty_feat)[4])
                for aid in candidates["appid"].tolist()
            ]
        candidates = candidates[keep_mask].reset_index(drop=True)
        if candidates.empty:
            return candidates

    scope_tag_set = set(scope_tags)
    scope_genre_set = set(scope_genres)

    cand_appids = candidates["appid"].astype(int).tolist()
    cand_feats = [feature_map.get(aid, empty_feat) for aid in cand_appids]

    if scope_tag_set:
        cand_tags = []
        cand_tag_sums = []
        for f in cand_feats:
            sub = {k: v for k, v in f[0].items() if k in scope_tag_set}
            cand_tags.append(sub)
            cand_tag_sums.append(float(sum(sub.values())))
    else:
        cand_tags = [f[0] for f in cand_feats]
        cand_tag_sums = [f[1] for f in cand_feats]

    if scope_genre_set:
        cand_genres = []
        cand_genre_sums = []
        for f in cand_feats:
            sub = {k: v for k, v in f[2].items() if k in scope_genre_set}
            cand_genres.append(sub)
            cand_genre_sums.append(float(sum(sub.values())))
    else:
        cand_genres = [f[2] for f in cand_feats]
        cand_genre_sums = [f[3] for f in cand_feats]

    cand_langs = [f[4] for f in cand_feats]

    n = len(candidates)
    use_tags = bool(weights.get("use_tags", True))
    w_tags = float(weights.get("w_tags", 0.65)) if use_tags else 0.0

    use_genres = bool(weights.get("use_genres", True))
    w_genres = float(weights.get("w_genres", 0.35)) if use_genres else 0.0

    use_score = bool(weights.get("use_score", True))
    w_score = float(weights.get("w_score", 0.25)) if use_score else 0.0

    use_langs = bool(weights.get("use_languages", False))
    w_langs = float(weights.get("w_languages", 0.15)) if use_langs else 0.0

    use_price = bool(weights.get("use_price", False))
    w_price = float(weights.get("w_price", 0.15)) if use_price else 0.0

    use_reviews = bool(weights.get("use_reviews", False))
    w_reviews = float(weights.get("w_reviews", 0.15)) if use_reviews else 0.0

    num_targets = len(targets_df)
    target_tag_freq: dict[int, int] = {}
    target_genre_freq: dict[int, int] = {}
    for t_aid in target_tuple:
        tm, _, gm, _, _ = feature_map.get(int(t_aid), empty_feat)
        eff_tm = {k: v for k, v in tm.items() if k in scope_tag_set} if scope_tag_set else tm
        eff_gm = {k: v for k, v in gm.items() if k in scope_genre_set} if scope_genre_set else gm
        for tid in eff_tm.keys():
            target_tag_freq[tid] = target_tag_freq.get(tid, 0) + 1
        for gid in eff_gm.keys():
            target_genre_freq[gid] = target_genre_freq.get(gid, 0) + 1

    prices_arr = pd.to_numeric(candidates["price_usd"], errors="coerce").to_numpy(dtype=np.float64)
    pos_arr = pd.to_numeric(candidates["positive"], errors="coerce").fillna(0).to_numpy(dtype=np.float64)
    neg_arr = pd.to_numeric(candidates["negative"], errors="coerce").fillna(0).to_numpy(dtype=np.float64)
    score_norm = np.clip(
        pd.to_numeric(candidates["score_rank"], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64) / 100.0,
        0.0,
        1.0,
    )

    sum_tags = np.zeros(n, dtype=np.float64)
    sum_genres = np.zeros(n, dtype=np.float64)
    sum_synergy = np.zeros(n, dtype=np.float64)
    sum_langs = np.zeros(n, dtype=np.float64)
    sum_price = np.zeros(n, dtype=np.float64)
    sum_reviews = np.zeros(n, dtype=np.float64)

    max_tags_arr = np.zeros(n, dtype=np.float64)
    max_genres = np.zeros(n, dtype=np.float64)
    max_synergy = np.zeros(n, dtype=np.float64)
    max_langs = np.zeros(n, dtype=np.float64)
    max_price = np.zeros(n, dtype=np.float64)
    max_reviews = np.zeros(n, dtype=np.float64)

    target_records = zip(
        targets_df["appid"].astype(int).tolist(),
        targets_df["price_usd"].tolist(),
        targets_df["positive"].fillna(0).astype(int).tolist(),
        targets_df["negative"].fillna(0).astype(int).tolist(),
    )

    for t_aid, t_price, t_pos, t_neg in target_records:
        raw_t_tags, _, raw_t_genres, _, t_langs = feature_map.get(t_aid, empty_feat)

        filtered_t_tags = {k: v for k, v in raw_t_tags.items() if k in scope_tag_set} if scope_tag_set else raw_t_tags
        filtered_t_genres = {k: v for k, v in raw_t_genres.items() if k in scope_genre_set} if scope_genre_set else raw_t_genres

        if num_targets > 1:
            t_tags = {
                tid: w * (1.0 + CONSENSUS_BETA * ((target_tag_freq.get(tid, 1) - 1) / (num_targets - 1)))
                for tid, w in filtered_t_tags.items()
            }
            t_genres = {
                gid: w * (1.0 + CONSENSUS_BETA * ((target_genre_freq.get(gid, 1) - 1) / (num_targets - 1)))
                for gid, w in filtered_t_genres.items()
            }
        else:
            t_tags = filtered_t_tags
            t_genres = filtered_t_genres

        t_tag_sum = float(sum(t_tags.values()))
        t_genre_sum = float(sum(t_genres.values()))

        if use_tags and w_tags > 0:
            s_t = np.fromiter(
                (_weighted_jaccard_fast(t_tags, t_tag_sum, ct, cs) for ct, cs in zip(cand_tags, cand_tag_sums)),
                dtype=np.float64,
                count=n,
            )
            sum_tags += s_t
            max_tags_arr = np.maximum(max_tags_arr, s_t)
        if use_genres and w_genres > 0:
            s_g = np.fromiter(
                (_weighted_jaccard_fast(t_genres, t_genre_sum, cg, cgs) for cg, cgs in zip(cand_genres, cand_genre_sums)),
                dtype=np.float64,
                count=n,
            )
            sum_genres += s_g
            max_genres = np.maximum(max_genres, s_g)
        if use_tags and use_genres and w_tags > 0 and w_genres > 0:
            s_syn = np.fromiter(
                (_cross_field_synergy(t_tags, t_genres, ct, cg) for ct, cg in zip(cand_tags, cand_genres)),
                dtype=np.float64,
                count=n,
            )
            sum_synergy += s_syn
            max_synergy = np.maximum(max_synergy, s_syn)
        if use_langs and w_langs > 0:
            s_l = np.fromiter((_language_coverage_sim(t_langs, s) for s in cand_langs), dtype=np.float64, count=n)
            sum_langs += s_l
            max_langs = np.maximum(max_langs, s_l)
        if use_price and w_price > 0:
            s_p = _price_sim_vec(t_price, prices_arr)
            sum_price += s_p
            max_price = np.maximum(max_price, s_p)
        if use_reviews and w_reviews > 0:
            s_r = _review_sim_vec(t_pos, t_neg, pos_arr, neg_arr)
            sum_reviews += s_r
            max_reviews = np.maximum(max_reviews, s_r)

    if num_targets == 1:
        agg_tags = sum_tags
        agg_genres = sum_genres
        agg_synergy = sum_synergy
        agg_langs = sum_langs
        agg_price = sum_price
        agg_reviews = sum_reviews
    else:
        agg_tags = 0.65 * (sum_tags / num_targets) + 0.35 * max_tags_arr
        agg_genres = 0.65 * (sum_genres / num_targets) + 0.35 * max_genres
        agg_synergy = 0.65 * (sum_synergy / num_targets) + 0.35 * max_synergy
        agg_langs = 0.65 * (sum_langs / num_targets) + 0.35 * max_langs
        agg_price = 0.65 * (sum_price / num_targets) + 0.35 * max_price
        agg_reviews = 0.65 * (sum_reviews / num_targets) + 0.35 * max_reviews

    has_rel_feature = (use_tags and w_tags > 0) or (use_genres and w_genres > 0) or (use_langs and w_langs > 0)
    if has_rel_feature:
        rel_signal = agg_tags * w_tags + agg_genres * w_genres + agg_langs * w_langs
        max_rel_w = max(w_tags + w_genres + w_langs, 1e-6)
        rel_ratio = np.clip(rel_signal / max_rel_w, 0.0, 1.0)
        score_gate = np.where(rel_signal > 0, 0.35 + 0.65 * np.minimum(1.0, rel_ratio / 0.35), 0.15)
    else:
        score_gate = 1.0

    total_active_weight = w_tags + w_genres + w_score + w_langs + w_price + w_reviews
    if total_active_weight <= 1e-9:
        sim_pct = np.zeros(n, dtype=np.float64)
    else:
        raw_weighted = (
            score_norm * w_score * score_gate
            + agg_tags * w_tags
            + agg_genres * w_genres
            + agg_langs * w_langs
            + agg_price * w_price
            + agg_reviews * w_reviews
        )
        if use_tags and use_genres and w_tags > 0 and w_genres > 0:
            raw_weighted = raw_weighted + (total_active_weight - raw_weighted) * (0.12 * agg_synergy)

        sim_pct = np.clip((raw_weighted / total_active_weight) * 100.0, 0.0, 100.0)

    candidates["sim_tags"] = agg_tags
    candidates["sim_genres"] = agg_genres
    candidates["sim_langs"] = agg_langs
    candidates["sim_price"] = agg_price
    candidates["sim_reviews"] = agg_reviews
    candidates["sim_pct"] = sim_pct

    candidates = candidates.sort_values(
        by=["sim_pct", "score_rank"],
        ascending=[False, False],
        na_position="last",
    ).reset_index(drop=True)

    return candidates


def compute_similar_games(
    df: pd.DataFrame,
    db_file: str,
    target_appids: list[int],
    weights: dict,
    filter_langs: list[str] | None = None,
    lang_match_all: bool = False,
    scope_tags: list[int] | None = None,
    scope_genres: list[int] | None = None,
) -> pd.DataFrame:
    """對外計算介面：回傳標準化 0% ~ 100% 相似度結果"""
    if df.empty or not target_appids:
        return df.iloc[0:0].copy()

    target_tuple = tuple(sorted(set(int(x) for x in target_appids)))
    weights_items = tuple(sorted((str(k), v) for k, v in weights.items()))
    langs_tuple = tuple(
        sorted(set(code for x in (filter_langs or []) if (code := normalize_lang_code(x))))
    )
    s_tags_tuple = tuple(sorted(set(int(x) for x in (scope_tags or []))))
    s_genres_tuple = tuple(sorted(set(int(x) for x in (scope_genres or []))))

    return _compute_similar_cached(
        db_file=db_file,
        db_sig=get_db_signature(db_file),
        max_tags=MAX_STORE_TAGS,
        target_tuple=target_tuple,
        weights_items=weights_items,
        filter_langs=langs_tuple,
        lang_match_all=bool(lang_match_all),
        scope_tags=s_tags_tuple,
        scope_genres=s_genres_tuple,
    )