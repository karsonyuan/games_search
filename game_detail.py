import html
import math
import streamlit as st
from steam_helpers import (
    TAG_ZH_MAP,
    fetch_game_detail_api,
    format_genre_zh,
    format_lang_zh,
    format_price,
    parse_json_list,
)


def _safe_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if math.isnan(f) else f
    except (TypeError, ValueError):
        return default


def _pick_text(primary, fallback=None) -> str:
    for v in (primary, fallback):
        if v is None or (isinstance(v, float) and math.isnan(v)):
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def _render_badges(
    items: list[str],
    bg_color: str = "#2a475e",
    text_color: str = "#66c0f4",
    highlight_items: set[str] | None = None,
):
    """將標籤陣列渲染為橫向排列的膠囊徽章"""
    if not items:
        st.caption("無資料")
        return

    highlight_items = highlight_items or set()
    spans = []
    for text in items:
        if text in highlight_items:
            style = (
                "display:inline-block;padding:4px 12px;margin:3px 6px 3px 0;"
                "border-radius:14px;font-size:0.88rem;font-weight:600;"
                "background:#1b4332;color:#74c69d;border:1px solid #40916c;"
            )
        else:
            style = (
                f"display:inline-block;padding:4px 12px;margin:3px 6px 3px 0;"
                f"border-radius:14px;font-size:0.88rem;"
                f"background:{bg_color};color:{text_color};"
            )
        spans.append(f'<span style="{style}">{html.escape(str(text))}</span>')

    st.markdown("".join(spans), unsafe_allow_html=True)


def render_detail_page(row, fallback_img_url: str, on_back):
    """渲染單款遊戲的完整詳細資訊畫面"""
    appid = int(row["appid"])
    store_url = f"https://store.steampowered.com/app/{appid}/"

    # 頂部操作列：返回按鈕 + 前往 Steam 商店
    top_left, _, top_right = st.columns([1.4, 3.2, 1.6])
    with top_left:
        st.button("⬅️ 返回遊戲列表", key="back_top", on_click=on_back, use_container_width=True)
    with top_right:
        st.link_button("🔗 開啟 Steam 商店頁面", store_url, use_container_width=True)

    st.divider()

    # 取得線上簡介
    with st.spinner("正在載入遊戲簡介..."):
        api_detail = fetch_game_detail_api(appid)

    title = _pick_text(row.get("zh_name"), row.get("name")) or f"AppID {appid}"
    en_raw = _pick_text(row.get("en_name"))
    en_title = en_raw if en_raw and en_raw != title else ""
    img_url = api_detail.get("header_image") or fallback_img_url

    score_rank = _safe_float(row.get("score_rank"))
    pos_rate = _safe_float(row.get("pos_rate"))
    ccu = int(_safe_float(row.get("ccu")))
    total_reviews = int(_safe_float(row.get("total_reviews")))
    positive = int(_safe_float(row.get("positive")))
    negative = int(_safe_float(row.get("negative")))

    # --- 主視覺區：封面圖 + 標題 + 核心數據 ---
    col_cover, col_main = st.columns([1.5, 2.5], vertical_alignment="top")

    with col_cover:
        st.image(img_url, use_container_width=True)
        devs = ", ".join(api_detail.get("developers") or [])
        pubs = ", ".join(api_detail.get("publishers") or [])
        if devs:
            st.caption(f"🛠️ 開發商：{devs}")
        if pubs and pubs != devs:
            st.caption(f"🏢 發行商：{pubs}")
        st.caption(f"🆔 AppID：`{appid}`")

    with col_main:
        st.markdown(f"# {title}")
        if en_title:
            st.markdown(f"#### {en_title}")

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("SteamDB 評分", f"{score_rank:.2f}")
        m2.metric("好評率", f"{pos_rate:.1f}%")
        m3.metric("同時在線 (CCU)", f"{ccu:,}")

        live_price = api_detail.get("price_text") or format_price(row.get("price_usd"))
        discount = api_detail.get("discount_percent") or 0
        m4.metric("售價", live_price, delta=f"-{discount}%" if discount > 0 else None)

        release = _pick_text(row.get("release_date")) or "未知"
        st.write(
            f"📅 **發售日期**：`{release}` ｜ "
            f"💬 **總評論數**：`{total_reviews:,}` 則"
            f"（👍 `{positive:,}` / 👎 `{negative:,}`）"
        )

        # --- 遊戲簡介 ---
        st.subheader("📝 遊戲簡介")
        short_desc = api_detail.get("short_description")
        if short_desc:
            st.info(short_desc)
        else:
            st.caption("目前無法取得此遊戲的公開商店簡介（可能已下架或未提供文字說明）。")

    st.divider()

    # --- TAG、類型、語言三欄區塊 ---
    c_tag, c_genre, c_lang = st.columns(3)

    with c_tag:
        st.subheader("🏷️ 熱門標籤 (TAG)")
        tag_ids = parse_json_list(row.get("store_tags"))
        tag_names = [
            TAG_ZH_MAP.get(int(tid), f"Tag #{tid}")
            for tid in tag_ids
            if str(tid).isdigit()
        ]
        _render_badges(tag_names, bg_color="#2a475e", text_color="#66c0f4")

    with c_genre:
        st.subheader("🎯 遊戲類型 (Genres)")
        genre_ids = parse_json_list(row.get("genres"))
        genre_names = [
            format_genre_zh(int(gid))
            for gid in genre_ids
            if str(gid).isdigit()
        ]
        if not genre_names and api_detail.get("api_genres"):
            genre_names = api_detail["api_genres"]
        _render_badges(genre_names, bg_color="#3d2c5e", text_color="#d0bfff")

    with c_lang:
        st.subheader("🌐 支援語言")
        lang_codes = parse_json_list(row.get("languages"))
        lang_names = [format_lang_zh(str(code)) for code in lang_codes]
        _render_badges(
            lang_names,
            bg_color="#2b2d42",
            text_color="#edf2f4",
            highlight_items={"繁體中文", "簡體中文", "英文"},
        )

    # --- 完整商店介紹（可展開） ---
    about_text = api_detail.get("about_the_game")
    if about_text and about_text != short_desc:
        st.write("")
        with st.expander("📖 查看完整遊戲介紹", expanded=False):
            st.write(about_text)

    # --- 商店截圖預覽 ---
    screenshots = api_detail.get("screenshots") or []
    if screenshots:
        st.subheader("🖼️ 遊戲畫面截圖")
        img_cols = st.columns(len(screenshots))
        for idx, shot_url in enumerate(screenshots):
            with img_cols[idx]:
                st.image(shot_url, use_container_width=True)

    st.divider()
    b_left, _, _ = st.columns([1.4, 3.2, 1.6])
    with b_left:
        st.button("⬅️ 返回遊戲列表", key="back_bottom", on_click=on_back, use_container_width=True)