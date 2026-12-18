import html
import base64
import logging
import math
import os
import time
import urllib.parse
import streamlit as st
import streamlit.components.v1 as components
from game_detail import render_detail_page
from similarity_engine import (
    DEFAULT_SELECTED_LANGS,
    DEFAULT_SIM_WEIGHTS,
    MAX_STORE_TAGS,
    compute_similar_games,
    get_default_sim_prefs,
    get_target_selectable_options,
    load_saved_sim_prefs,
    save_sim_prefs,
)
from steam_helpers import (
    GENRE_LABELS,
    LANGUAGE_LABELS,
    TAG_LABELS,
    fetch_header_urls,
    format_country_label,
    format_genre_label,
    format_price,
    format_tag_label,
    get_db_signature,
    load_games_df,
    normalize_lang_code,
)
from sync_page import render_sync_page
from sync_worker import get_sync_manager, init_db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "game_data/steam_games.db")
PAGE_SIZE = 20  # 每頁顯示幾款，避免一次載入過多圖片
COMPARE_LOG_FILE = os.path.join(BASE_DIR, "system_data/compare_actions.log")
ICON_FILE = os.path.join(BASE_DIR, "logo/logo.png")




@st.cache_data(show_spinner=False)
def load_icon_data_uri(path: str) -> str | None:
    if not path or not os.path.exists(path):
        return None
    ext = os.path.splitext(path)[1].lower()
    mime_map = {
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
    }
    mime = mime_map.get(ext)
    if not mime:
        return None
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"

SORT_OPTIONS = {
    "SteamDB 好評分 (score_rank)": "score_rank",
    "同時在線人數 (ccu)": "ccu",
    "總評論數 (total_reviews)": "total_reviews",
    "發售日期 (release_date)": "release_date",
    "價格 (price_usd)": "price_usd",
}
COL_TO_SORT_LABEL = {v: k for k, v in SORT_OPTIONS.items()}

st.set_page_config(
    page_title="Steam 遊戲推薦平台",
    page_icon=ICON_FILE if os.path.exists(ICON_FILE) else "🎮",
    layout="wide",
)


def _safe_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if math.isnan(f) else f
    except (TypeError, ValueError):
        return default


def _pick_text(primary, fallback: str = "") -> str:
    for v in (primary, fallback):
        if v is None or (isinstance(v, float) and math.isnan(v)):
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def get_games_df_fast(db_file: str, freeze_during_sync: bool = False):
    if freeze_during_sync and "_stable_db_sig" in st.session_state:
        sig = st.session_state["_stable_db_sig"]
    else:
        sig = get_db_signature(db_file)
        st.session_state["_stable_db_sig"] = sig
    return load_games_df(db_file, sig)


def _handle_sync_finished(snap: dict, scope_app: bool = False):
    """同步完成或中斷後，統一清快取、顯示通知並重新整理"""
    finished_at = snap.get("finished_at")
    if not finished_at:
        return

    # 剛開啟或重整網頁時，若此連線未曾見過同步執行中，靜默記住舊的 finished_at，
    # 避免把磁碟上殘留的舊狀態當成剛完成，造成不必要的 rerun 與通知閃現
    if not st.session_state.get("_saw_sync_running", False):
        if "_handled_sync_finished_at" not in st.session_state:
            st.session_state["_handled_sync_finished_at"] = finished_at
            return

    if st.session_state.get("_handled_sync_finished_at") == finished_at:
        return

    st.session_state["_handled_sync_finished_at"] = finished_at
    st.session_state["_saw_sync_running"] = False
    load_games_df.clear()
    st.session_state.pop("_stable_db_sig", None)

    if snap.get("error"):
        st.session_state["_sync_done_notice"] = ("error", f"⚠️ 背景同步中斷：{snap['error']}")
    else:
        st.session_state["_sync_done_notice"] = (
            "success",
            f"✅ 背景同步完成！已自動更新資料庫與遊戲列表（共 {int(snap.get('db_total') or 0):,} 款遊戲）",
        )

    if scope_app:
        st.rerun(scope="app")
    else:
        st.rerun()

@st.fragment(run_every=2)
def render_live_sync_banner(sync_manager):
    """同步進行中每 2 秒自動局部刷新進度，完成後自動清快取並重載整頁資料"""
    snap = sync_manager.get_snapshot()

    if snap["running"]:
        pct = min(max(float(snap.get("progress") or 0.0), 0.0), 1.0)
        detail = snap.get("detail") or ""
        st.info(
            f"🔄 **背景同步進行中｜{snap['step_title']}（{pct * 100:.1f}%）**  \n"
            f"{detail}（可隨時自由瀏覽遊戲，完成後將自動更新列表）"
        )
        st.progress(pct)
        return

    _handle_sync_finished(snap, scope_app=True)


# =====================================================================
# 選項過濾與永久記憶核心
# =====================================================================

def get_scoped_selectable_options(db_file: str, compare_ids: list[int]) -> tuple[list[int], list[int], list[str]]:
    """
    嚴格取得「目前比較清單中遊戲」實際擁有的且有對應名稱的標籤、類型、語言；
    若清單為空則全部回傳空陣列。
    """
    if not compare_ids:
        return [], [], []
    raw_tags, raw_genres, raw_langs = get_target_selectable_options(db_file, compare_ids)
    return (
        [t for t in raw_tags if int(t) in TAG_LABELS],
        [g for g in raw_genres if int(g) in GENRE_LABELS],
        [lc for lc in raw_langs if normalize_lang_code(lc) in LANGUAGE_LABELS],
    )


def get_sim_prefs() -> dict:
    if "sim_prefs" not in st.session_state or not isinstance(st.session_state["sim_prefs"], dict):
        st.session_state["sim_prefs"] = load_saved_sim_prefs()
    return st.session_state["sim_prefs"]


def prune_prefs_to_compare_games(compare_ids: list[int]) -> tuple[list[int], list[int], list[str]]:
    """
    確保 prefs 中已勾選的標籤、類型、國家/語言，只保留存在於目前比較清單遊戲中的項目，
    自動清除上次殘留或不屬於目前遊戲的選項。
    """
    prefs = get_sim_prefs()
    avail_tags, avail_genres, avail_langs = get_scoped_selectable_options(DB_FILE, compare_ids)

    avail_tag_set = set(avail_tags)
    avail_genre_set = set(avail_genres)
    avail_lang_set = set(avail_langs)

    old_tags = list(prefs.get("scope_tags") or [])
    old_genres = list(prefs.get("scope_genres") or [])
    old_langs = list(prefs.get("filter_langs") or [])

    new_tags = [t for t in old_tags if t in avail_tag_set]
    new_genres = [g for g in old_genres if g in avail_genre_set]
    new_langs = [lc for lc in old_langs if lc in avail_lang_set]

    if new_tags != old_tags or new_genres != old_genres or new_langs != old_langs:
        prefs["scope_tags"] = new_tags
        prefs["scope_genres"] = new_genres
        prefs["filter_langs"] = new_langs
        save_sim_prefs(prefs)

    return avail_tags, avail_genres, avail_langs


def sync_single_widget_to_prefs(pref_key: str, widget_key: str):
    """單一元件變動時，只更新該欄位並立刻寫入本地 JSON"""
    prefs = get_sim_prefs()
    if widget_key in st.session_state:
        prefs[pref_key] = st.session_state[widget_key]
        save_sim_prefs(prefs)


def flush_drawer_widgets_to_prefs():
    """在按下「查找」或「收合」前，把抽屜內目前有渲染的元件數值全部同步寫入 sim_prefs 與 JSON"""
    prefs = get_sim_prefs()
    for k in DEFAULT_SIM_WEIGHTS:
        wkey = f"_wgt_sim_{k}"
        if wkey in st.session_state:
            prefs[k] = st.session_state[wkey]
    if "_wgt_sim_lang_match_all" in st.session_state:
        prefs["lang_match_all"] = bool(st.session_state["_wgt_sim_lang_match_all"])
    save_sim_prefs(prefs)


def reset_all_sim_prefs_to_default():
    """只有在按下「↺ 全部重置」時，才恢復所有勾選與數字為初始預設值"""
    defaults = get_default_sim_prefs()
    avail_tags, avail_genres, avail_langs = get_scoped_selectable_options(
        DB_FILE, list(st.session_state.get("compare_appids") or [])
    )
    defaults["scope_tags"] = [t for t in (defaults.get("scope_tags") or []) if t in set(avail_tags)]
    defaults["scope_genres"] = [g for g in (defaults.get("scope_genres") or []) if g in set(avail_genres)]
    defaults["filter_langs"] = [lc for lc in (defaults.get("filter_langs") or []) if lc in set(avail_langs)]

    st.session_state["sim_prefs"] = dict(defaults)
    for k, default_val in DEFAULT_SIM_WEIGHTS.items():
        st.session_state[f"_wgt_sim_{k}"] = default_val
    st.session_state["_wgt_sim_lang_match_all"] = bool(defaults.get("lang_match_all", False))
    save_sim_prefs(defaults)


def inject_theme_sync_script():
    """在前端即時監聽 Streamlit 主題切換，不需等待 Python rerun"""
    components.html(
        """
        <script>
        (function() {
            const parentWin = window.parent;
            const parentDoc = parentWin.document;

            function syncTheme() {
                const app = parentDoc.querySelector('.stApp') || parentDoc.body;
                const bg = parentWin.getComputedStyle(app).backgroundColor;
                const match = bg && bg.match(/\\d+/g);
                if (!match || match.length < 3) return;

                // 計算背景亮度（大於 128 視為 Light 模式）
                const luminance = 0.299 * Number(match[0]) + 0.587 * Number(match[1]) + 0.114 * Number(match[2]);
                const nextTheme = luminance > 128 ? 'light' : 'dark';

                if (parentDoc.body.getAttribute('data-custom-theme') !== nextTheme) {
                    parentDoc.body.setAttribute('data-custom-theme', nextTheme);
                }
            }

            syncTheme();

            if (!parentWin.__simDrawerThemeObserver) {
                const observer = new MutationObserver(() => {
                    requestAnimationFrame(syncTheme);
                });
                observer.observe(parentDoc.head, { childList: true, subtree: true, characterData: true });
                observer.observe(parentDoc.documentElement, { attributes: true, attributeFilter: ['style', 'class'] });
                parentWin.__simDrawerThemeObserver = observer;
            }
        })();
        </script>
        """,
        height=0,
    )


def build_custom_css(drawer_open: bool) -> str:
    if drawer_open:
        drawer_css = """
        /* === Dark 模式（預設） === */
        div[data-testid="stVerticalBlockBorderWrapper"]:has(#sim-drawer-anchor),
        div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) {
            position: fixed !important;
            left: 0 !important;
            top: 68px !important;
            width: 410px !important;
            max-width: 92vw !important;
            max-height: calc(100vh - 82px) !important;
            overflow-y: auto !important;
            z-index: 99980 !important;
            background: #0e1117 !important;
            border: 1.5px solid rgba(102, 192, 244, 0.55) !important;
            border-left: none !important;
            border-radius: 0 16px 16px 0 !important;
            padding: 14px 16px !important;
            box-shadow: 8px 10px 32px rgba(0, 0, 0, 0.52) !important;
            transition: background 0.2s ease, box-shadow 0.2s ease, color 0.2s ease !important;
        }

        /* === Light 模式 === */
        body[data-custom-theme="light"] div[data-testid="stVerticalBlockBorderWrapper"]:has(#sim-drawer-anchor),
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) {
            background: linear-gradient(180deg, #ffffff 0%, #eef7ff 100%) !important;
            color: #1e293b !important;
            border: none !important;
            box-shadow: 6px 8px 28px rgba(15, 23, 42, 0.18) !important;
        }
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) p,
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) label,
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) span,
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) h1,
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) h2,
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) h3,
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) h4 {
            color: #1e293b !important;
        }
        """
    else:
        drawer_css = """
        /* === Dark 模式（預設） === */
        div[data-testid="stVerticalBlockBorderWrapper"]:has(#sim-drawer-anchor),
        div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) {
            position: fixed !important;
            left: 0 !important;
            top: 26% !important;
            width: 56px !important;
            min-width: 56px !important;
            max-width: 56px !important;
            z-index: 99980 !important;
            background: #1b2838 !important;
            border: 1.5px solid rgba(102, 192, 244, 0.65) !important;
            border-left: none !important;
            border-radius: 0 12px 12px 0 !important;
            padding: 4px 3px !important;
            box-shadow: 4px 6px 18px rgba(0, 0, 0, 0.4) !important;
            transition: all 0.2s ease !important;
        }
        div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) button {
            padding: 10px 2px !important;
            min-height: 118px !important;
            line-height: 1.35 !important;
            font-weight: 800 !important;
            font-size: 13px !important;
            white-space: pre-line !important;
            border: none !important;
            background: transparent !important;
        }
        div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor):hover {
            width: 62px !important;
            max-width: 62px !important;
            border-color: #66c0f4 !important;
        }

        /* === Light 模式 === */
        body[data-custom-theme="light"] div[data-testid="stVerticalBlockBorderWrapper"]:has(#sim-drawer-anchor),
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) {
            background: linear-gradient(180deg, #ffffff 0%, #e6f4ff 100%) !important;
            border: none !important;
            box-shadow: 4px 6px 18px rgba(15, 23, 42, 0.16) !important;
        }
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor) button {
            color: #0284c7 !important;
        }
        body[data-custom-theme="light"] div[data-testid="stVerticalBlock"]:has(> div[data-testid="stElementContainer"] #sim-drawer-anchor):hover {
            background: linear-gradient(180deg, #f8fcff 0%, #d8eeff 100%) !important;
            box-shadow: 6px 8px 22px rgba(2, 132, 199, 0.22) !important;
        }
        """

    return f"""
    <style>
    /* 隱藏 number_input 右側的加減微調按鈕 */
    button[data-testid="stNumberInputStepDown"],
    button[data-testid="stNumberInputStepUp"] {{
        display: none;
    }}

    /* 封面圖懸停動畫 */
    a.game-img-link img {{
        transition: transform 0.18s ease, filter 0.18s ease;
    }}
    a.game-img-link:hover img {{
        transform: scale(1.03);
        filter: brightness(1.08);
    }}

    /* 標題與排名懸停高亮 */
    a.game-card-link:hover .game-title-text {{
        color: #66c0f4 !important;
        text-decoration: underline !important;
    }}
    a.game-card-link:hover .game-rank-text {{
        color: #66c0f4 !important;
    }}

    /* 直接把原生頂欄（內含 Deploy 與右上角 Settings/主題選單）改成 Topbar */
    header[data-testid="stHeader"] {{
        height: 56px !important;
        background: rgba(14, 17, 23, 0.92) !important;
        border-bottom: 1px solid rgba(102, 192, 244, 0.28) !important;
        backdrop-filter: blur(8px);
        z-index: 99990 !important;
    }}
    body[data-custom-theme="light"] header[data-testid="stHeader"] {{
        background: rgba(255, 255, 255, 0.95) !important;
        border-bottom: 1px solid rgba(15, 23, 42, 0.12) !important;
    }}

    /* 讓右側 Deploy 與 ⋮ 選單垂直置中於 Topbar（56px 為自訂高度） */
    header[data-testid="stHeader"] [data-testid="stToolbar"] {{
        height: 56px !important;
        top: 0 !important;
        right: 1rem !important;
        align-items: center !important;
    }}

    /* 放在 Topbar 左側的標題 */
    .topbar-brand {{
        position: fixed;
        top: 0;
        left: 20px;
        height: 56px;
        display: flex;
        align-items: center;
        gap: 8px;
        z-index: 99992;
        font-size: 18px;
        font-weight: 800;
        color: #f1f5f9;
        white-space: nowrap;
        pointer-events: none;
    }}
    body[data-custom-theme="light"] .topbar-brand {{
        color: #0f172a;
    }}

    /* 內容區上方留白配合 56px Topbar，避免標題被蓋到 */
    .stMainBlockContainer,
    .block-container {{
        padding-top: 4.5rem !important;
    }}

    {drawer_css}
    </style>
    """


def render_checkbox_popover(
    button_label: str,
    options: list,
    pref_key: str,
    format_func,
    widget_prefix: str,
    empty_hint: str = "目前沒有可勾選的項目",
    default_preset: list | None = None,
    default_preset_label: str = "恢復預設",
    extra_footer_fn=None,
):
    """
    點擊按鈕後彈出勾選小框（Popover + Checkboxes）：
    - 嚴格只顯示所選遊戲實際擁有的項目；不屬於所選遊戲的舊勾選一律自動剔除。
    """
    prefs = get_sim_prefs()
    option_set = set(options)

    # 清除不屬於目前選項的舊勾選狀態
    valid_prefix = f"{widget_prefix}_chk_"
    valid_keys = {f"{valid_prefix}{opt}" for opt in options}
    for k in list(st.session_state.keys()):
        if k.startswith(valid_prefix) and k not in valid_keys:
            del st.session_state[k]

    selected_list = [x for x in prefs.get(pref_key, []) if x in option_set]
    if selected_list != list(prefs.get(pref_key, [])):
        prefs[pref_key] = selected_list
        save_sim_prefs(prefs)
    selected_set = set(selected_list)

    with st.popover(button_label, use_container_width=True):
        if not options:
            st.caption(empty_hint)
            return

        if default_preset is not None:
            scoped_preset = [x for x in default_preset if x in option_set]
            bc1, bc2 = st.columns(2)
            with bc1:
                if st.button(
                    default_preset_label,
                    key=f"{widget_prefix}_preset_btn",
                    disabled=(len(scoped_preset) == 0),
                    use_container_width=True,
                ):
                    prefs[pref_key] = list(scoped_preset)
                    save_sim_prefs(prefs)
                    st.rerun()
            with bc2:
                if st.button("清空（不限）", key=f"{widget_prefix}_clear_btn", use_container_width=True):
                    prefs[pref_key] = []
                    save_sim_prefs(prefs)
                    st.rerun()
        else:
            if st.button("清空勾選（恢復全比）", key=f"{widget_prefix}_clear_btn", use_container_width=True):
                prefs[pref_key] = []
                save_sim_prefs(prefs)
                st.rerun()

        list_box = st.container(height=210) if len(options) > 7 else st.container()
        with list_box:
            for opt in options:
                chk_key = f"{widget_prefix}_chk_{opt}"
                st.session_state[chk_key] = (opt in selected_set)

                def _on_toggle(
                    item=opt,
                    k=chk_key,
                    p_key=pref_key,
                    allowed=option_set,
                ):
                    p = get_sim_prefs()
                    cur = [x for x in p.get(p_key, []) if x in allowed]
                    if st.session_state.get(k, False):
                        if item in allowed and item not in cur:
                            cur.append(item)
                    else:
                        cur = [x for x in cur if x != item]
                    p[p_key] = cur
                    save_sim_prefs(p)

                st.checkbox(format_func(opt), key=chk_key, on_change=_on_toggle)

        if extra_footer_fn is not None:
            extra_footer_fn()


def init_sim_session_state():
    qp = st.query_params
    get_sim_prefs()

    if "compare_appids" not in st.session_state:
        raw_cmp = qp.get("cmp", "")
        parsed_ids = []
        for part in str(raw_cmp).split(","):
            part = part.strip()
            if part.isdigit() and int(part) not in parsed_ids:
                parsed_ids.append(int(part))
        st.session_state.compare_appids = parsed_ids

    if "sim_drawer_open" not in st.session_state:
        st.session_state.sim_drawer_open = False

    if "sim_mode_active" not in st.session_state:
        st.session_state.sim_mode_active = (qp.get("sim") == "1") and bool(st.session_state.compare_appids)

    if "sim_page" not in st.session_state:
        raw_sp = qp.get("spage", "1")
        st.session_state.sim_page = int(raw_sp) if str(raw_sp).isdigit() and int(raw_sp) >= 1 else 1


def sync_sim_query_params():
    compare_ids = st.session_state.compare_appids
    if compare_ids:
        cmp_str = ",".join(str(x) for x in compare_ids)
        if st.query_params.get("cmp") != cmp_str:
            st.query_params["cmp"] = cmp_str
    elif "cmp" in st.query_params:
        del st.query_params["cmp"]

    if st.session_state.sim_mode_active and compare_ids:
        if st.query_params.get("sim") != "1":
            st.query_params["sim"] = "1"
        sp_str = str(st.session_state.sim_page)
        if st.query_params.get("spage") != sp_str:
            st.query_params["spage"] = sp_str
    else:
        if "sim" in st.query_params:
            del st.query_params["sim"]
        if "spage" in st.query_params:
            del st.query_params["spage"]


def _clear_compare_selections():
    """清空比較清單中的遊戲，並一併清除不屬於遊戲的標籤/類型/語言勾選（保留比重數字）"""
    st.session_state.compare_appids = []
    st.session_state.sim_mode_active = False
    prune_prefs_to_compare_games([])


def get_compare_logger() -> logging.Logger:
    """建立獨立 logger，避免 Streamlit rerun 時重複輸出 log"""
    logger = logging.getLogger("steam_compare_action")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler = logging.FileHandler(COMPARE_LOG_FILE, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    return logger


@st.cache_resource(show_spinner=False)
def reset_compare_log_on_startup() -> bool:
    """Streamlit 伺服器啟動時只執行一次：先關閉舊 handler 再刪除 log 檔"""
    logger = logging.getLogger("steam_compare_action")
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)

    if os.path.exists(COMPARE_LOG_FILE):
        try:
            os.remove(COMPARE_LOG_FILE)
        except OSError:
            with open(COMPARE_LOG_FILE, "w", encoding="utf-8"):
                pass
    return True


def toggle_compare_appid(appid: int, title: str):
    appid = int(appid)
    current = list(st.session_state.compare_appids)
    if appid in current:
        current.remove(appid)
        st.session_state.compare_appids = current
        if not current:
            _clear_compare_selections()
        else:
            prune_prefs_to_compare_games(current)
        get_compare_logger().info(
            "按下「已在清單（取消比較）」｜移除遊戲：%s（AppID: %s，目前清單共 %d 款）",
            title,
            appid,
            len(current),
        )
        st.toast(f"已從比較清單移除「{title}」")
    else:
        current.append(appid)
        st.session_state.compare_appids = current
        prune_prefs_to_compare_games(current)
        get_compare_logger().info(
            "按下「選擇比較」｜加入遊戲：%s（AppID: %s，目前清單共 %d 款）",
            title,
            appid,
            len(current),
        )
        st.toast(f"✅ 已加入「{title}」至比較清單（目前共 {len(current)} 款）")


def get_current_sim_weights() -> dict:
    prefs = get_sim_prefs()
    return {
        k: prefs.get(k, default_val)
        for k, default_val in DEFAULT_SIM_WEIGHTS.items()
    }


def render_left_compare_drawer(df):
    """渲染固定在畫面最左側的可收合相似度比較抽屜"""
    compare_ids: list[int] = st.session_state.compare_appids
    drawer_open: bool = st.session_state.sim_drawer_open
    prefs = get_sim_prefs()

    # 無論抽屜是否展開，先確保勾選內容嚴格限定在目前比較清單遊戲內
    avail_tags, avail_genres, avail_langs = prune_prefs_to_compare_games(compare_ids)

    with st.container(border=True):
        st.markdown('<div id="sim-drawer-anchor"></div>', unsafe_allow_html=True)

        # 抽屜收合時僅渲染側邊按鈕，確保選取遊戲時極速不卡頓
        if not drawer_open:
            tab_label = f"🔍\n相\n似\n比\n較\n({len(compare_ids)})"
            if st.button(tab_label, key="btn_open_sim_drawer", help="點擊展開相似度比較清單", use_container_width=True):
                st.session_state.sim_drawer_open = True
                st.rerun()
            return

        # 每次展開抽屜時，若元件 key 不存在，從永久記憶 sim_prefs 補回
        for k, default_val in DEFAULT_SIM_WEIGHTS.items():
            wkey = f"_wgt_sim_{k}"
            if wkey not in st.session_state:
                st.session_state[wkey] = prefs.get(k, default_val)
        if "_wgt_sim_lang_match_all" not in st.session_state:
            st.session_state["_wgt_sim_lang_match_all"] = bool(prefs.get("lang_match_all", False))

        h_col1, h_col2 = st.columns([2.4, 1], vertical_alignment="center")
        with h_col1:
            st.markdown(f"**🎯 相似度比較清單 ({len(compare_ids)})**")
        with h_col2:
            if st.button("◀ 收合", key="btn_close_sim_drawer", use_container_width=True):
                flush_drawer_widgets_to_prefs()
                st.session_state.sim_drawer_open = False
                st.rerun()

        if not compare_ids:
            st.info("尚未加入任何遊戲。請在右側遊戲列點擊「➕ 選擇比較」。")
        else:
            name_lookup = {}
            matched_rows = df[df["appid"].isin(compare_ids)]
            for _, r in matched_rows.iterrows():
                aid_int = int(r["appid"])
                name_lookup[aid_int] = _pick_text(r["zh_name"], r["name"]) or f"AppID {aid_int}"

            for idx, aid in enumerate(list(compare_ids), 1):
                g_title = name_lookup.get(aid, f"AppID {aid}")
                item_c1, item_c2 = st.columns([4.2, 0.9], vertical_alignment="center")
                with item_c1:
                    st.markdown(
                        f'<div style="font-size:14px;font-weight:700;padding:4px 8px;'
                        f'border-radius:6px;background:rgba(102,192,244,0.12);'
                        f'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
                        f'{idx}. {html.escape(str(g_title))}'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
                with item_c2:
                    if st.button("✕", key=f"rm_cmp_{aid}", help="移除此遊戲"):
                        rem = [x for x in compare_ids if x != aid]
                        st.session_state.compare_appids = rem
                        if not rem:
                            _clear_compare_selections()
                        else:
                            prune_prefs_to_compare_games(rem)
                        get_compare_logger().info(
                            "按下「抽屜 ✕（移除）」｜移除遊戲：%s（AppID: %s，目前清單共 %d 款）",
                            g_title,
                            aid,
                            len(rem),
                        )
                        st.rerun()

            if len(compare_ids) >= 2:
                st.caption("💡 多款遊戲共同擁有的標籤／類型（如都有「動作」）會自動往上疊加比重。")
            if st.button("🗑️ 清空比較遊戲（保留比重）", key="btn_clear_cmp_all", use_container_width=True):
                removed_items = [
                    f"{name_lookup.get(aid, f'AppID {aid}')}（AppID: {aid}）"
                    for aid in compare_ids
                ]
                flush_drawer_widgets_to_prefs()
                _clear_compare_selections()
                get_compare_logger().info(
                    "按下「清空比較遊戲」｜移除遊戲：%s（共移除 %d 款，目前清單共 0 款）",
                    "、".join(removed_items),
                    len(removed_items),
                )
                st.rerun()

        st.divider()
        st.markdown("**🎛️ 勾選比對項目（僅限所選遊戲內容）**")

        eff_langs = list(prefs.get("filter_langs") or [])
        eff_tags = list(prefs.get("scope_tags") or [])
        eff_genres = list(prefs.get("scope_genres") or [])

        # 1. 支援國家/語言勾選小框
        if not avail_langs:
            lang_btn_label = "🌍 支援語言：請先選取比較遊戲"
        elif eff_langs:
            lang_btn_label = f"🌍 支援語言：已勾選 {len(eff_langs)} / {len(avail_langs)} 項"
        else:
            lang_btn_label = f"🌍 支援語言：全部（共 {len(avail_langs)} 項，不選＝全比）"

        def _sim_lang_footer():
            st.divider()
            st.checkbox(
                "必須同時支援全部勾選語言（不勾＝支援任一即可）",
                key="_wgt_sim_lang_match_all",
                on_change=sync_single_widget_to_prefs,
                args=("lang_match_all", "_wgt_sim_lang_match_all"),
            )

        render_checkbox_popover(
            button_label=lang_btn_label,
            options=avail_langs,
            pref_key="filter_langs",
            format_func=format_country_label,
            widget_prefix="sim_lang",
            empty_hint="請先在右側加入比較遊戲，此處只會顯示所選遊戲支援的語言",
            default_preset=DEFAULT_SELECTED_LANGS,
            default_preset_label="預設（美／繁／簡）",
            extra_footer_fn=_sim_lang_footer,
        )

        # 2. 商店標籤勾選小框
        if not avail_tags:
            tag_btn_label = "🏷️ 比對標籤：請先選取比較遊戲"
        elif eff_tags:
            tag_btn_label = f"🏷️ 比對標籤：已勾選 {len(eff_tags)} / {len(avail_tags)} 項"
        else:
            tag_btn_label = f"🏷️ 比對標籤：全部（共 {len(avail_tags)} 項，不選＝全比）"

        render_checkbox_popover(
            button_label=tag_btn_label,
            options=avail_tags,
            pref_key="scope_tags",
            format_func=format_tag_label,
            widget_prefix="sim_tag",
            empty_hint="請先在右側加入比較遊戲，此處只會顯示所選遊戲擁有的標籤",
        )

        # 3. 遊戲類型勾選小框
        if not avail_genres:
            genre_btn_label = "🎮 比對類型：請先選取比較遊戲"
        elif eff_genres:
            genre_btn_label = f"🎮 比對類型：已勾選 {len(eff_genres)} / {len(avail_genres)} 項"
        else:
            genre_btn_label = f"🎮 比對類型：全部（共 {len(avail_genres)} 項，不選＝全比）"

        render_checkbox_popover(
            button_label=genre_btn_label,
            options=avail_genres,
            pref_key="scope_genres",
            format_func=format_genre_label,
            widget_prefix="sim_genre",
            empty_hint="請先在右側加入比較遊戲，此處只會顯示所選遊戲擁有的類型",
        )

        st.divider()
        w_hdr1, w_hdr2 = st.columns([2.1, 1.3], vertical_alignment="center")
        with w_hdr1:
            st.markdown("**⚖️ 比對維度與比重（自動記憶）**")
        with w_hdr2:
            if st.button(
                "↺ 全部重置",
                key="btn_reset_sim_weights",
                help="將所有勾選項目與比重數字恢復為初始預設",
                on_click=reset_all_sim_prefs_to_default,
                use_container_width=True,
            ):
                st.toast("↺ 已重置所有勾選與比重為預設值")

        weight_items = [
            ("use_tags", "w_tags", f"商店標籤 (前 {MAX_STORE_TAGS} 個 Tag)"),
            ("use_genres", "w_genres", "遊戲類型 (Genres)"),
            ("use_score", "w_score", "SteamDB 評分 (score_rank)"),
            ("use_languages", "w_languages", "支援語言 (Languages)"),
            ("use_price", "w_price", "價格相近度 (Price)"),
            ("use_reviews", "w_reviews", "正負評表現 (Pos/Neg)"),
        ]

        for use_key, w_key, label in weight_items:
            use_wkey = f"_wgt_sim_{use_key}"
            val_wkey = f"_wgt_sim_{w_key}"
            wc1, wc2 = st.columns([2.3, 1.1], vertical_alignment="center")
            with wc1:
                enabled = st.checkbox(
                    label,
                    key=use_wkey,
                    on_change=sync_single_widget_to_prefs,
                    args=(use_key, use_wkey),
                )
            with wc2:
                st.number_input(
                    f"{label}比重",
                    min_value=0.0,
                    max_value=5.0,
                    step=0.05,
                    format="%.2f",
                    key=val_wkey,
                    disabled=not enabled,
                    label_visibility="collapsed",
                    on_change=sync_single_widget_to_prefs,
                    args=(w_key, val_wkey),
                )

        st.write("")
        if st.button(
            "🔍 查找相似遊戲",
            key="btn_run_similarity_search",
            type="primary",
            disabled=(len(compare_ids) == 0),
            use_container_width=True,
        ):
            flush_drawer_widgets_to_prefs()
            st.session_state.sim_mode_active = True
            st.session_state.sim_drawer_open = False
            st.session_state.sim_page = 1
            st.session_state.scroll_top_token = str(time.time_ns())
            st.rerun()


def manage_list_scroll(scroll_top_token: str, reset_saved_scroll: bool = False):
    reset_flag = "true" if reset_saved_scroll else "false"
    components.html(
        f"""
        <script>
            // {time.time()}
            (() => {{
                const win = window.parent;
                const doc = win.document;
                const storage = win.sessionStorage;

                const getScrollContainers = () => {{
                    const list = [];
                    const candidates = [
                        doc.querySelector('[data-testid="stAppViewContainer"]'),
                        doc.querySelector('[data-testid="stMain"]'),
                        doc.querySelector('section.main'),
                        doc.querySelector('section.stMain'),
                        doc.documentElement,
                        doc.body
                    ];
                    candidates.forEach(el => {{
                        if (el && !list.includes(el)) list.push(el);
                    }});
                    const anchor = doc.getElementById("page-top");
                    let p = anchor ? anchor.parentElement : null;
                    while (p) {{
                        if (!list.includes(p)) list.push(p);
                        p = p.parentElement;
                    }}
                    return list;
                }};

                const getCurrentScrollTop = () => {{
                    let maxTop = win.scrollY || 0;
                    getScrollContainers().forEach(el => {{
                        if (el.scrollTop > maxTop) maxTop = el.scrollTop;
                    }});
                    return maxTop;
                }};

                const applyScrollTop = (y) => {{
                    getScrollContainers().forEach(el => {{
                        if (el.scrollHeight > el.clientHeight || el.scrollTop > 0) {{
                            try {{
                                el.scrollTo({{ top: y, behavior: "instant" }});
                            }} catch (e) {{
                                el.scrollTop = y;
                            }}
                        }}
                    }});
                    try {{
                        win.scrollTo({{ top: y, behavior: "instant" }});
                    }} catch (e) {{
                        win.scrollTo(0, y);
                    }}
                }};

                if (!win.__steamCardClickBound) {{
                    win.__steamCardClickBound = true;
                    doc.addEventListener("click", (e) => {{
                        const link = e.target && e.target.closest("a.game-card-link");
                        if (link) {{
                            storage.setItem("steam_saved_scroll", String(getCurrentScrollTop()));
                            storage.setItem("steam_restore_pending", "1");
                        }}
                    }}, true);
                }}

                if ({reset_flag}) {{
                    storage.removeItem("steam_restore_pending");
                    storage.removeItem("steam_saved_scroll");
                }}

                const token = "{scroll_top_token}";
                const lastToken = storage.getItem("steam_last_scroll_token") || "";
                if (token && token !== lastToken) {{
                    storage.setItem("steam_last_scroll_token", token);
                    storage.removeItem("steam_restore_pending");
                    storage.removeItem("steam_saved_scroll");
                    applyScrollTop(0);
                    setTimeout(() => applyScrollTop(0), 60);
                    setTimeout(() => applyScrollTop(0), 180);
                    return;
                }}

                if (storage.getItem("steam_restore_pending") === "1") {{
                    const savedY = parseFloat(storage.getItem("steam_saved_scroll") || "0");
                    const restore = () => applyScrollTop(savedY);
                    restore();
                    setTimeout(restore, 40);
                    setTimeout(restore, 140);
                    setTimeout(() => {{
                        restore();
                        storage.removeItem("steam_restore_pending");
                    }}, 320);
                }}
            }})();
        </script>
        """,
        height=0,
    )


def render_game_cards_and_pagination(
    data,
    desired_qp: dict,
    page_state_key: str,
    key_prefix: str,
    reset_saved_scroll: bool = False,
    show_similarity_score: bool = False,
):
    """渲染遊戲列表卡片（標準化相似度 0% ~ 100%）"""
    total_rows = len(data)
    total_pages = max(1, (total_rows + PAGE_SIZE - 1) // PAGE_SIZE)
    raw_pg = st.session_state.get(page_state_key, 1)
    cur_pg = int(raw_pg) if raw_pg is not None else 1
    st.session_state[page_state_key] = min(max(1, cur_pg), total_pages)
    page = st.session_state[page_state_key]

    start = (page - 1) * PAGE_SIZE
    page_df = data.iloc[start : start + PAGE_SIZE]

    mode_hint = "依標準化相似度（最高 100%）由高到低排序" if show_similarity_score else "點擊排名、圖片或標題查看詳情"
    st.caption(f"共找到 {total_rows:,} 款遊戲（第 {page} / {total_pages:,} 頁，每頁 {PAGE_SIZE} 款）｜{mode_hint}")

    page_appids = tuple(int(x) for x in page_df["appid"].tolist())
    header_urls = fetch_header_urls(page_appids)
    compare_set = set(int(x) for x in st.session_state.compare_appids)

    for rank, row in page_df.iterrows():
        appid = int(row["appid"])
        fallback_img = f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"
        img_url = header_urls.get(appid, fallback_img)

        title = _pick_text(row["zh_name"], row["name"]) or f"AppID {appid}"
        en_name = _pick_text(row["en_name"])
        sub_title = en_name if en_name and en_name != title else ""
        release = _pick_text(row["release_date"]) or "未知"
        price_str = format_price(row["price_usd"])

        score_rank = _safe_float(row["score_rank"])
        pos_rate = _safe_float(row["pos_rate"])
        total_reviews = int(_safe_float(row["total_reviews"]))
        positive = int(_safe_float(row["positive"]))
        negative = int(_safe_float(row["negative"]))
        ccu = int(_safe_float(row["ccu"]))

        link_params = {"appid": appid, **desired_qp}
        detail_href = html.escape("?" + urllib.parse.urlencode(link_params), quote=True)
        safe_img = html.escape(str(img_url), quote=True)
        safe_title = html.escape(str(title))
        safe_sub = html.escape(str(sub_title))
        safe_release = html.escape(str(release))
        safe_price = html.escape(str(price_str))

        with st.container(border=True):
            c_rank, c_img, c_info, c_stats, c_action = st.columns(
                [0.5, 1.3, 2.45, 1.5, 0.95], vertical_alignment="center"
            )

            with c_rank:
                st.markdown(
                    f'<a id="game-card-{appid}" href="{detail_href}" target="_self" class="game-card-link" '
                    f'style="display:flex;align-items:center;justify-content:center;text-decoration:none;color:inherit;">'
                    f'<span class="game-rank-text" style="font-size:25px;font-weight:900;opacity:0.88;">#{rank + 1}</span>'
                    f'</a>',
                    unsafe_allow_html=True,
                )

            with c_img:
                st.markdown(
                    f'<a href="{detail_href}" target="_self" class="game-card-link game-img-link" '
                    f'style="display:block;border-radius:8px;overflow:hidden;background:#1b2838;aspect-ratio:460/215;">'
                    f'<img src="{safe_img}" alt="{safe_title}" loading="lazy" '
                    f'style="width:100%;height:100%;object-fit:cover;display:block;" />'
                    f'</a>',
                    unsafe_allow_html=True,
                )

            with c_info:
                sub_html = (
                    f'<div style="font-size:15px;opacity:0.72;margin-bottom:8px;">{safe_sub}</div>'
                    if safe_sub
                    else ""
                )
                st.markdown(
                    f'<a href="{detail_href}" target="_self" class="game-card-link" '
                    f'style="display:block;text-decoration:none;color:inherit;padding:4px 0;">'
                    f'<div class="game-title-text" style="font-size:26px;font-weight:900;line-height:1.25;margin-bottom:6px;">'
                    f'{safe_title}'
                    f'</div>'
                    f'{sub_html}'
                    f'<div style="font-size:15px;opacity:0.92;">'
                    f'📅 發售日：<code>{safe_release}</code> ｜ 💰 價格：<strong>{safe_price}</strong>'
                    f'</div>'
                    f'</a>',
                    unsafe_allow_html=True,
                )

            with c_stats:
                if show_similarity_score:
                    sim_pct = _safe_float(row["sim_pct"])
                    sim_tags = _safe_float(row["sim_tags"])
                    sim_genres = _safe_float(row["sim_genres"])
                    st.metric(label="🎯 綜合相似度", value=f"{sim_pct:.1f}%")
                    st.write(
                        f"🏷️ 標籤 {sim_tags*100:.0f}% ｜ 🎮 類型 {sim_genres*100:.0f}% ｜ ⭐ {score_rank:.1f}"
                    )
                    st.caption(
                        f"👍 {pos_rate:.1f}% 好評（{total_reviews:,} 則）｜ 🔥 CCU: {ccu:,}"
                    )
                else:
                    st.metric(label="SteamDB 評分", value=f"{score_rank:.2f}")
                    st.write(f"👍 {pos_rate:.1f}% 好評（共 {total_reviews:,} 則）")
                    st.caption(f"➕ {positive:,} / ➖ {negative:,} ｜ 🔥 CCU: {ccu:,}")

            with c_action:
                is_selected = appid in compare_set
                btn_text = "✅ 已在清單" if is_selected else "➕ 選擇比較"
                btn_type = "primary" if is_selected else "secondary"
                if st.button(
                    btn_text,
                    key=f"{key_prefix}_cmp_{appid}",
                    type=btn_type,
                    use_container_width=True,
                ):
                    toggle_compare_appid(appid, title)
                    st.rerun()

    st.divider()

    def go_prev():
        cur = int(st.session_state.get(page_state_key) or 1)
        if cur > 1:
            st.session_state[page_state_key] = cur - 1
            st.session_state.scroll_top_token = str(time.time_ns())

    def go_next():
        cur = int(st.session_state.get(page_state_key) or 1)
        if cur < total_pages:
            st.session_state[page_state_key] = cur + 1
            st.session_state.scroll_top_token = str(time.time_ns())

    def on_page_change():
        st.session_state.scroll_top_token = str(time.time_ns())

    _, b_prev, b_input, b_next, _ = st.columns([2, 1.2, 1.5, 1.2, 2], vertical_alignment="bottom")

    with b_prev:
        st.button("⬅️ 上一頁", key=f"{key_prefix}_prev", on_click=go_prev, disabled=(page <= 1), use_container_width=True)

    with b_input:
        st.number_input(
            f"頁碼（共 {total_pages:,} 頁）",
            min_value=1,
            max_value=total_pages,
            step=1,
            key=page_state_key,
            on_change=on_page_change,
        )

    with b_next:
        st.button("下一頁 ➡️", key=f"{key_prefix}_next", on_click=go_next, disabled=(page >= total_pages), use_container_width=True)

    manage_list_scroll(
        scroll_top_token=st.session_state.scroll_top_token,
        reset_saved_scroll=reset_saved_scroll,
    )


def get_selected_appid():
    raw = st.query_params.get("appid")
    if raw is not None and str(raw).isdigit():
        return int(raw)
    return None


def close_detail():
    if "appid" in st.query_params:
        del st.query_params["appid"]


# =====================================================================
# 主流程
# =====================================================================

reset_compare_log_on_startup()
init_sim_session_state()

st.html(build_custom_css(drawer_open=st.session_state.sim_drawer_open))
inject_theme_sync_script()

if not os.path.exists(DB_FILE):
    _c = init_db(DB_FILE)
    _c.close()

# --- 位置 3：取代原本 st.markdown('<div class="topbar-brand">...', ...) 那行 ---
st.markdown('<div id="page-top"></div>', unsafe_allow_html=True)

icon_uri = load_icon_data_uri(ICON_FILE)
if icon_uri:
    safe_uri = html.escape(icon_uri, quote=True)
    brand_icon_html = (
        f'<img src="{safe_uri}" alt="網站圖示" '
        f'style="width:28px;height:28px;object-fit:contain;display:block;flex-shrink:0;" />'
    )
else:
    brand_icon_html = "<span>🎮</span>"

st.markdown(
    f'<div class="topbar-brand">{brand_icon_html}<span>Steam 遊戲推薦平台</span></div>',
    unsafe_allow_html=True,
)

sync_manager = get_sync_manager()
sync_snap = sync_manager.get_snapshot()
df = get_games_df_fast(DB_FILE, freeze_during_sync=bool(sync_snap["running"]))
selected_appid = get_selected_appid()

# --- 分支 A：單一遊戲詳細畫面 ---
if selected_appid is not None:
    matched = df[df["appid"] == selected_appid]

    if matched.empty:
        st.warning("找不到該遊戲資料。")
        st.button("⬅️ 返回遊戲列表", on_click=close_detail)
    else:
        row = matched.iloc[0]
        fallback_url = f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{selected_appid}/header.jpg"
        render_detail_page(row, fallback_url, on_back=close_detail)

# --- 分支 B：主分頁 ---
else:
    # 固定保留單一佔位槽在 st.tabs 上方，避免進度列或完成通知出現／消失時
    # 讓 st.tabs 位置偏移而被重置回第一個分頁
    sync_banner_slot = st.empty()

    if sync_snap["running"]:
        st.session_state["_saw_sync_running"] = True
        with sync_banner_slot.container():
            render_live_sync_banner(sync_manager)
    else:
        _handle_sync_finished(sync_snap, scope_app=False)
        notice = st.session_state.pop("_sync_done_notice", None)
        if notice:
            level, msg = notice
            with sync_banner_slot.container():
                if level == "error":
                    st.error(msg)
                else:
                    st.success(msg)
        else:
            sync_banner_slot.empty()

    tab_preview, tab_sync = st.tabs(["🎮 遊戲排序預覽", "⚙️ 資料庫背景同步"])

    # ==================== 分頁 1：遊戲列表預覽 & 相似度查找 ====================
    with tab_preview:
        render_left_compare_drawer(df)

        if "scroll_top_token" not in st.session_state:
            st.session_state.scroll_top_token = ""

        # ---------- 視圖 1：相似度查找結果清單 ----------
        if st.session_state.sim_mode_active and st.session_state.compare_appids:
            compare_ids = list(st.session_state.compare_appids)
            prefs = get_sim_prefs()
            weights = get_current_sim_weights()

            filter_langs = list(prefs.get("filter_langs") or [])
            lang_match_all = bool(prefs.get("lang_match_all", False))
            scope_tags = list(prefs.get("scope_tags") or [])
            scope_genres = list(prefs.get("scope_genres") or [])

            top_c1, top_c2 = st.columns([3.5, 1.2], vertical_alignment="center")
            with top_c1:
                st.markdown(
                    '<div style="font-size: 40px; font-weight: 900; line-height: 1.2; margin: 0 0 6px 0;">'
                    '🎯 相似遊戲推薦清單'
                    '</div>',
                    unsafe_allow_html=True,
                )
            with top_c2:
                if st.button("⬅️ 返回全部遊戲預覽", type="secondary", use_container_width=True):
                    st.session_state.sim_mode_active = False
                    st.session_state.scroll_top_token = str(time.time_ns())
                    st.rerun()

            target_rows = df[df["appid"].isin(compare_ids)]
            target_names = [
                _pick_text(r["zh_name"], r["name"]) or f"AppID {int(r['appid'])}"
                for _, r in target_rows.iterrows()
            ]

            active_parts = []
            if weights["use_tags"]:
                active_parts.append(f"標籤 ×{weights['w_tags']:.2f}")
            if weights["use_genres"]:
                active_parts.append(f"類型 ×{weights['w_genres']:.2f}")
            if weights["use_score"]:
                active_parts.append(f"評分 ×{weights['w_score']:.2f}")
            if weights["use_languages"]:
                active_parts.append(f"語言 ×{weights['w_languages']:.2f}")
            if weights["use_price"]:
                active_parts.append(f"價格 ×{weights['w_price']:.2f}")
            if weights["use_reviews"]:
                active_parts.append(f"正負評 ×{weights['w_reviews']:.2f}")

            scope_notes = [
                ("語言範圍：" + "、".join(format_country_label(x) for x in filter_langs)) if filter_langs else "語言範圍：不限",
                ("指定比對標籤：" + "、".join(format_tag_label(x) for x in scope_tags)) if scope_tags else f"比對標籤：前 {MAX_STORE_TAGS} 標籤全比",
                ("指定比對類型：" + "、".join(format_genre_label(x) for x in scope_genres)) if scope_genres else "比對類型：全部類型",
            ]

            formula_text = " + ".join(active_parts) if active_parts else "未啟用任何比重（全為 0）"
            st.info(
                f"**比對基準遊戲（{len(target_names)} 款）：** {'、'.join(target_names)}  \n"
                f"**比對範圍：** {' ｜ '.join(scope_notes)}  \n"
                f"**目前比重公式（標準化 0%～100%）：** {formula_text}"
            )

            sim_df = compute_similar_games(
                df=df,
                db_file=DB_FILE,
                target_appids=compare_ids,
                weights=weights,
                filter_langs=filter_langs,
                lang_match_all=lang_match_all,
                scope_tags=scope_tags,
                scope_genres=scope_genres,
            )

            sim_total_pages = max(1, (len(sim_df) + PAGE_SIZE - 1) // PAGE_SIZE)
            raw_sp = st.session_state.get("sim_page", 1)
            st.session_state.sim_page = min(max(1, int(raw_sp) if raw_sp is not None else 1), sim_total_pages)

            sync_sim_query_params()

            desired_qp = {
                "sim": "1",
                "spage": str(st.session_state.sim_page),
                "cmp": ",".join(str(x) for x in compare_ids),
            }
            render_game_cards_and_pagination(
                data=sim_df,
                desired_qp=desired_qp,
                page_state_key="sim_page",
                key_prefix="sim",
                reset_saved_scroll=False,
                show_similarity_score=True,
            )

        # ---------- 視圖 2：一般遊戲排序預覽 ----------
        else:
            qp = st.query_params
            if "sort_label" not in st.session_state:
                default_col = qp.get("sort", "score_rank")
                st.session_state.sort_label = COL_TO_SORT_LABEL.get(default_col, list(SORT_OPTIONS.keys())[0])
            if "order_label" not in st.session_state:
                st.session_state.order_label = "由低到高" if qp.get("asc") == "1" else "由高到低"
            if "keyword" not in st.session_state:
                st.session_state.keyword = qp.get("kw", "")
            if "page" not in st.session_state:
                raw_page = qp.get("page", "1")
                st.session_state.page = int(raw_page) if str(raw_page).isdigit() and int(raw_page) >= 1 else 1

            st.markdown(
                '<div style="font-size: 42px; font-weight: 900; line-height: 1.2; margin: 0 0 12px 0;">'
                '🎮 Steam 遊戲排序預覽'
                '</div>',
                unsafe_allow_html=True,
            )

            col_sort, col_order, col_search = st.columns([2, 1.2, 2.5])

            with col_sort:
                sort_label = st.selectbox("排序依據", list(SORT_OPTIONS.keys()), key="sort_label")
            with col_order:
                order_label = st.radio("順序", ["由高到低", "由低到高"], horizontal=True, key="order_label")
                ascending = order_label == "由低到高"
            with col_search:
                keyword = st.text_input("關鍵字搜尋（中／英文名）", placeholder="輸入遊戲名稱...", key="keyword")

            current_filter = (sort_label, ascending, keyword.strip())
            if "last_filter" not in st.session_state:
                st.session_state.last_filter = current_filter

            reset_saved_scroll = False
            if st.session_state.last_filter != current_filter:
                st.session_state.page = 1
                st.session_state.last_filter = current_filter
                reset_saved_scroll = True

            data = df
            if keyword.strip():
                kw = keyword.strip().lower()
                mask = (
                    data["zh_name"].fillna("").str.lower().str.contains(kw, regex=False)
                    | data["en_name"].fillna("").str.lower().str.contains(kw, regex=False)
                    | data["name"].fillna("").str.lower().str.contains(kw, regex=False)
                )
                data = data[mask]

            sort_col = SORT_OPTIONS[sort_label]
            data = data.sort_values(by=sort_col, ascending=ascending, na_position="last").reset_index(drop=True)

            total_rows = len(data)
            total_pages = max(1, (total_rows + PAGE_SIZE - 1) // PAGE_SIZE)
            raw_p = st.session_state.get("page", 1)
            st.session_state.page = min(max(1, int(raw_p) if raw_p is not None else 1), total_pages)

            sync_sim_query_params()

            desired_qp = {
                "page": str(st.session_state.page),
                "sort": sort_col,
                "asc": "1" if ascending else "0",
            }
            if keyword.strip():
                desired_qp["kw"] = keyword.strip()
            elif "kw" in st.query_params:
                del st.query_params["kw"]

            # 保留 cmp 給卡片超連結使用，避免點進詳情頁時遺失比較清單
            if st.session_state.compare_appids:
                desired_qp["cmp"] = ",".join(str(x) for x in st.session_state.compare_appids)

            for k, v in desired_qp.items():
                if st.query_params.get(k) != v:
                    st.query_params[k] = v

            render_game_cards_and_pagination(
                data=data,
                desired_qp=desired_qp,
                page_state_key="page",
                key_prefix="main",
                reset_saved_scroll=reset_saved_scroll,
                show_similarity_score=False,
            )

    # ==================== 分頁 2：資料庫背景同步中心 ====================
    with tab_sync:
        render_sync_page(db_file=DB_FILE)