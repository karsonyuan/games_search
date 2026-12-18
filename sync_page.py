import os
import time
import streamlit as st
from steam_helpers import load_games_df
from sync_worker import DEFAULT_CONFIG, find_local_kaggle_json, get_sync_manager

PIPELINE_STEPS = [
    ("STEP_A", "步驟 A", "Kaggle 資料載入與篩選"),
    ("STEP_BC", "步驟 B/C", "SteamClient 讀取 PICS"),
    ("STEP_D", "步驟 D", "寫入 SQLite 資料庫"),
    ("STEP_E", "步驟 E", "補齊 0 評論遊戲正負評"),
]


def _render_step_tracker(current_code: str):
    """視覺化顯示目前進行到哪一個步驟"""
    order = [code for code, _, _ in PIPELINE_STEPS]
    current_idx = (
        order.index(current_code)
        if current_code in order
        else (-1 if current_code in ("IDLE", "INIT") else len(order))
    )

    cols = st.columns(len(PIPELINE_STEPS))
    for idx, (code, short_name, desc) in enumerate(PIPELINE_STEPS):
        if current_code == "DONE" or idx < current_idx:
            badge = "✅ 已完成"
            border_color = "#2d6a4f"
            bg = "rgba(45, 106, 79, 0.18)"
        elif idx == current_idx:
            badge = "🔄 進行中"
            border_color = "#1d4ed8"
            bg = "rgba(29, 78, 216, 0.22)"
        else:
            badge = "⏳ 等待中"
            border_color = "rgba(128, 128, 128, 0.35)"
            bg = "rgba(128, 128, 128, 0.06)"

        with cols[idx]:
            st.markdown(
                f'<div style="border:1.5px solid {border_color};background:{bg};border-radius:10px;padding:12px 14px;">'
                f'<div style="font-size:13px;opacity:0.85;margin-bottom:4px;">{badge}</div>'
                f'<div style="font-size:18px;font-weight:800;margin-bottom:2px;">{short_name}</div>'
                f'<div style="font-size:13px;opacity:0.8;">{desc}</div>'
                f'</div>',
                unsafe_allow_html=True,
            )


def _render_live_monitor_body():
    manager = get_sync_manager()
    snap = manager.get_snapshot()

    _render_step_tracker(snap["step_code"])
    st.write("")

    with st.container(border=True):
        st.subheader(snap["step_title"])
        st.write(snap["detail"])
        st.progress(min(max(float(snap["progress"]), 0.0), 1.0))

        elapsed_str = "0 秒"
        if snap["started_at"]:
            end_t = snap["finished_at"] or time.time()
            sec = int(max(0, end_t - snap["started_at"]))
            mins, secs = divmod(sec, 60)
            hrs, mins = divmod(mins, 60)
            elapsed_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"

        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("資料庫總遊戲數", f"{snap['db_total']:,}" if snap["db_total"] else "—")
        m2.metric("僅更新數值", f"{snap['metrics_updated']:,}")
        m3.metric("完整寫入 PICS", f"{snap['full_upserted']:,}")
        m4.metric("已補回真實評論", f"{snap['reviews_backfilled']:,}")
        m5.metric("已執行時間", elapsed_str)

    st.subheader("📜 即時執行紀錄")
    logs = snap["logs"]
    if logs:
        st.code("\n".join(logs[-40:]), language="text")
    else:
        st.caption("尚無執行紀錄，點擊上方「🚀 開始背景同步」即可啟動。")


def render_sync_page(db_file: str = "game_data/steam_games.db"):
    """渲染獨立的資料庫背景同步與監控分頁"""
    manager = get_sync_manager()
    running = manager.is_running()

    st.markdown(
        '<div style="font-size: 38px; font-weight: 900; line-height: 1.2; margin: 0 0 8px 0;">'
        '⚙️ Steam 資料庫背景同步中心'
        '</div>',
        unsafe_allow_html=True,
    )
    st.caption("同步任務在獨立背景子行程運作（所有 sleep 等待皆不阻塞主畫面），你可隨時切回「🎮 遊戲排序預覽」繼續瀏覽。")

    # 檢查本機是否已有舊資料（資料庫或快取 JSON）
    has_local_db = os.path.exists(db_file) and os.path.getsize(db_file) > 0
    has_local_json = find_local_kaggle_json(DEFAULT_CONFIG["kaggle_dataset"]) is not None
    has_any_local = has_local_db or has_local_json

    # --- 精簡參數設定區（最低評論門檻=5、排除 Playtest=True 固定套用預設值） ---
    with st.expander("🛠️ 同步參數設定", expanded=not running):
        mode_options = [
            "🌐 上網更新抓取（檢查最新資料並依快取天數更新）",
            "📦 直接使用本機舊資料（不上網抓取；若無舊資料則自動上網）",
        ]
        selected_mode = st.radio(
            "資料更新方式",
            mode_options,
            index=0,
            horizontal=True,
            disabled=running,
        )
        fetch_online = selected_mode == mode_options[0]

        if not fetch_online and not has_any_local:
            st.warning("⚠️ 目前本機尚未發現舊資料庫或舊快取檔，啟動時將依規則**自動改為上網更新抓取**。")

        d_col1, d_col2 = st.columns([1.4, 1.6], vertical_alignment="center")
        with d_col1:
            change_expire = st.checkbox(
                "變更 PICS 資料過期天數（預設 30 天）",
                value=False,
                disabled=running or (not fetch_online and has_any_local),
            )
        with d_col2:
            pics_expire_days = st.number_input(
                "過期重新抓取天數（0 = 強制全部重抓並更新日期）",
                min_value=0,
                max_value=365,
                value=int(DEFAULT_CONFIG["pics_expire_days"]),
                step=1,
                disabled=running or (not change_expire) or (not fetch_online and has_any_local),
            )
        if not change_expire:
            pics_expire_days = int(DEFAULT_CONFIG["pics_expire_days"])

        r_col1, r_col2 = st.columns([1.4, 1.6], vertical_alignment="center")
        with r_col1:
            backfill_zero = st.checkbox(
                "主流程結束後自動執行步驟 E（補齊 0 評論遊戲）",
                value=True,
                disabled=running or (not fetch_online and has_any_local),
            )
        with r_col2:
            review_delay = st.number_input(
                "補評論間隔秒數 (review_delay)",
                min_value=0.1,
                max_value=10.0,
                value=float(DEFAULT_CONFIG["review_delay"]),
                step=0.1,
                disabled=running or (not fetch_online and has_any_local) or (not backfill_zero),
            )

    # --- 操作按鈕列 ---
    btn_start, btn_stop, btn_refresh_cache, _ = st.columns([1.4, 1.4, 1.8, 2.4])

    with btn_start:
        if st.button("🚀 開始背景同步", type="primary", disabled=running, use_container_width=True):
            st.session_state["_saw_sync_running"] = True
            manager.start({
                "db_file": db_file,
                "fetch_online": bool(fetch_online),
                "pics_expire_days": int(pics_expire_days),
                "review_delay": float(review_delay),
                "backfill_zero_reviews": bool(backfill_zero),
            })
            st.rerun()

    with btn_stop:
        if st.button("⏹️ 安全停止任務", disabled=not running, use_container_width=True):
            manager.stop()
            st.rerun()

    with btn_refresh_cache:
        if st.button("🔄 同步最新資料至預覽列表", use_container_width=True):
            load_games_df.clear()
            st.toast("✅ 已清除預覽快取，切回「遊戲排序預覽」即可看到最新資料！")

    st.divider()

    @st.fragment(run_every=2.5 if running else None)
    def _auto_monitor():
        _render_live_monitor_body()

    _auto_monitor()