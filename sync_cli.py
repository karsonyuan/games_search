import collections
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from sync_worker import (
    DEFAULT_CONFIG,
    STOP_FLAG_FILE,
    STATUS_FILE,
    UPDATE_METRICS_SQL,
    UPSERT_FULL_SQL,
    SteamPICSClient,
    calc_steamdb_score,
    clean_backup_fields,
    find_local_kaggle_json,
    cleanup_kaggle_cache,
    init_db,
    load_pics_cache_dates,
    need_pics_update,
    parse_app_data,
    should_include_game,
    write_status_atomic,
)


class FileSyncReporter:
    """以原子寫入更新 sync_status.json，並透過 sync_stop.flag 接收停止訊號"""

    def __init__(self, status_file: str = STATUS_FILE, stop_flag_file: str = STOP_FLAG_FILE):
        self.status_file = status_file
        self.stop_flag_file = stop_flag_file
        self._logs: collections.deque[str] = collections.deque(maxlen=250)
        self._state = {
            "running": True,
            "step_code": "INIT",
            "step_title": "初始化 SQLite 資料庫",
            "detail": "正在建立 WAL 模式連線與檢查本機舊資料...",
            "progress": 0.02,
            "started_at": time.time(),
            "finished_at": None,
            "db_total": 0,
            "qualified_total": 0,
            "metrics_updated": 0,
            "full_upserted": 0,
            "reviews_backfilled": 0,
            "zero_confirmed": 0,
            "error": None,
        }
        self._flush()

    def _flush(self):
        payload = dict(self._state)
        payload["logs"] = list(self._logs)
        write_status_atomic(payload, self.status_file)

    def log(self, msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._logs.append(f"[{ts}] {msg}")
        self._flush()

    def update(self, **kwargs):
        self._state.update(kwargs)
        self._flush()

    def inc(self, key: str, amount: int = 1):
        self._state[key] = int(self._state.get(key) or 0) + amount
        self._flush()

    def get_int(self, key: str) -> int:
        return int(self._state.get(key) or 0)

    def stop_requested(self) -> bool:
        return os.path.exists(self.stop_flag_file)

    def sleep_interruptible(self, seconds: float) -> bool:
        """分段等待，確保按下停止按鈕時能盡快中斷"""
        if seconds <= 0:
            return self.stop_requested()
        deadline = time.monotonic() + seconds
        while True:
            if self.stop_requested():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.2, remaining))


def _safe_reconnect(
    reporter: FileSyncReporter,
    old_client: SteamPICSClient,
    wait_seconds: float,
) -> SteamPICSClient:
    try:
        old_client.logout()
    except Exception:
        pass
    if reporter.sleep_interruptible(wait_seconds):
        return old_client
    c = SteamPICSClient()
    try:
        c.anonymous_login()
    except Exception as e:
        reporter.log(f"⚠️ 重新匿名登入失敗 ({e})，將於下次重試再連...")
    return c


def _fetch_steam_reviews(reporter: FileSyncReporter, appid: int, max_retries: int):
    payload = json.dumps({
        "appid": appid,
        "languages": ["all"],
        "purchase_type": 1,
        "review_type": 0,
        "num_per_page": 1,
    })
    url = (
        "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/?"
        + urllib.parse.urlencode({"input_json": payload})
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})

    for attempt in range(max_retries):
        if reporter.stop_requested():
            return None
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            q = (data.get("response") or data).get("query_summary") or {}
            pos = q.get("total_positive")
            neg = q.get("total_negative")
            if pos is not None and neg is not None:
                return int(pos), int(neg)
            return None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = 15 * (attempt + 1)
                reporter.log(f"⚠️ HTTP 429 限流，等待 {wait} 秒後重試 appid={appid}...")
                if reporter.sleep_interruptible(wait):
                    return None
            else:
                reporter.log(f"❌ HTTP {e.code} appid={appid}: {e.reason}")
                return None
        except Exception as e:
            reporter.log(f"❌ 查詢失敗 appid={appid}: {type(e).__name__}: {e}")
            if reporter.sleep_interruptible(3):
                return None
    return None


def _migrate_legacy_json_if_empty(
    reporter: FileSyncReporter,
    conn: sqlite3.Connection,
    json_path: str,
):
    count = conn.execute("SELECT COUNT(*) FROM steam_games;").fetchone()[0]
    if count > 0 or not os.path.exists(json_path):
        return

    reporter.log(f"📦 偵測到資料庫為空且存在舊快取 {json_path}，正在自動匯入...")
    with open(json_path, "r", encoding="utf-8") as f:
        old_data = json.load(f)

    rows = []
    for appid_str, r in old_data.items():
        if not str(appid_str).isdigit():
            continue
        name = (r.get("name") or "").strip()
        if not name:
            continue
        en_name = (r.get("en_name") or "").strip() or name
        zh_name = (r.get("zh_name") or "").strip() or name
        pics_updated_at = (r.get("pics_updated_at") or "").strip() or "1970-01-01"
        score_val = r.get("score_rank")
        score_rank = float(score_val) if score_val is not None else 0.0

        rows.append((
            int(r.get("appid") or appid_str),
            name,
            int(r.get("positive") or 0),
            int(r.get("negative") or 0),
            r.get("price_usd"),
            int(r.get("ccu") or 0),
            score_rank,
            en_name,
            zh_name,
            r.get("release_date"),
            json.dumps(r.get("store_tags") or [], ensure_ascii=False),
            json.dumps(r.get("genres") or [], ensure_ascii=False),
            json.dumps(r.get("languages") or [], ensure_ascii=False),
            pics_updated_at,
        ))

    with conn:
        conn.executemany(UPSERT_FULL_SQL, rows)
    reporter.log(f"✅ 已將舊快取的 {len(rows)} 款遊戲匯入 SQLite！")


def _backfill_missing_reviews(
    reporter: FileSyncReporter,
    conn: sqlite3.Connection,
    cfg: dict,
):
    reporter.update(
        step_code="STEP_E",
        step_title="步驟 E：補齊 0 評論遊戲真實正負評",
        detail="正在查詢資料庫內 positive=0 且 negative=0 的遊戲清單...",
        progress=0.0,
    )

    rows = conn.execute("""
        SELECT appid, name
        FROM steam_games
        WHERE positive = 0 AND negative = 0
        ORDER BY ccu DESC, appid ASC;
    """).fetchall()

    total = len(rows)
    if total == 0:
        reporter.log("✅ 資料庫內沒有正負評皆為 0 的遊戲，跳過補評論步驟。")
        reporter.update(progress=1.0, detail="無需補評論（資料庫皆已有評論紀錄）")
        return

    reporter.log(f"🔎 [步驟 E] 共有 {total:,} 款正負評皆為 0 的遊戲，開始依熱門度補齊...")

    pending_updates = []
    commit_every = int(cfg["review_commit_every"])
    delay = float(cfg["review_delay"])
    retries = int(cfg["review_max_retries"])

    try:
        for idx, (appid, name) in enumerate(rows, 1):
            if reporter.stop_requested():
                break

            reporter.update(
                progress=idx / total,
                detail=f"正在查詢 [{idx:,}/{total:,}]：{name[:28]} (AppID: {appid})",
            )

            res = _fetch_steam_reviews(reporter, appid, max_retries=retries)
            if res is not None:
                pos, neg = res
                score = calc_steamdb_score(pos, neg)
                if pos > 0 or neg > 0:
                    pending_updates.append((pos, neg, score, appid))
                    reporter.inc("reviews_backfilled", 1)
                    reporter.log(f"[{idx}/{total}] ✅ {appid} {name[:26]} -> +{pos:,} / -{neg:,} (score: {score})")
                else:
                    pending_updates.append((0, 0, 0.0, appid))
                    reporter.inc("zero_confirmed", 1)
                    reporter.log(f"[{idx}/{total}] ⚪ {appid} {name[:26]} -> 真的 0 評論")

            if len(pending_updates) >= commit_every:
                with conn:
                    conn.executemany(
                        "UPDATE steam_games SET positive = ?, negative = ?, score_rank = ? WHERE appid = ?;",
                        pending_updates,
                    )
                pending_updates.clear()

            if reporter.sleep_interruptible(delay):
                break
    finally:
        if pending_updates:
            with conn:
                conn.executemany(
                    "UPDATE steam_games SET positive = ?, negative = ?, score_rank = ? WHERE appid = ?;",
                    pending_updates,
                )
        reporter.log(f"✅ 補評論步驟結束，本次共補回 {reporter.get_int('reviews_backfilled'):,} 款真實正負評。")


def run_pipeline(cfg: dict):
    reporter = FileSyncReporter()
    db_file = cfg["db_file"]
    conn = None
    client = None

    try:
        reporter.log(f"📂 正在連線至 SQLite 資料庫 ({db_file})...")
        conn = init_db(db_file)
        _migrate_legacy_json_if_empty(reporter, conn, cfg["legacy_json_file"])
        pics_cache_dates = load_pics_cache_dates(conn)
        reporter.update(db_total=len(pics_cache_dates))
        reporter.log(f"✅ 資料庫就緒！目前庫存共有 {len(pics_cache_dates):,} 款遊戲。")

        if reporter.stop_requested():
            raise InterruptedError()

        want_online = bool(cfg.get("fetch_online", True))
        local_backup_file = find_local_kaggle_json(cfg["kaggle_dataset"])
        has_any_old_data = (len(pics_cache_dates) > 0) or (local_backup_file is not None)

        if not want_online and not has_any_old_data:
            effective_online = True
            reporter.log("⚠️ 偵測到本機完全沒有舊資料庫或舊快取檔，依規則自動切換為「上網更新抓取」！")
        else:
            effective_online = want_online
            if not effective_online:
                reporter.log("📦 已啟用「直接使用本機舊資料」模式（本次不上網抓取）。")

        if not effective_online and local_backup_file is None and len(pics_cache_dates) > 0:
            reporter.update(
                running=False,
                step_code="DONE",
                step_title="✅ 已直接使用本機現有資料庫",
                detail=f"目前資料庫已有 {len(pics_cache_dates):,} 款遊戲（未連網更新）。",
                progress=1.0,
                finished_at=time.time(),
            )
            reporter.log(f"✅ 本機已有 {len(pics_cache_dates):,} 款遊戲且無需重新下載舊備份檔，直接完成！")
            return

        # --- 步驟 A：載入並過濾 Kaggle 資料集（附耗時 log） ---
        if effective_online:
            reporter.update(
                step_code="STEP_A",
                step_title="步驟 A：上網檢查並載入 Kaggle 資料集",
                detail=f"正在檢查 / 下載 {cfg['kaggle_dataset']} (僅抓取 games.json)...",
                progress=0.1,
            )
            reporter.log(f"🌐 正在上網檢查並載入 Kaggle 資料集 ({cfg['kaggle_dataset']})...")
            import kagglehub

            try:
                # 指定 path="games.json"，只下載 JSON，完全不抓 CSV
                downloaded = kagglehub.dataset_download(
                    cfg["kaggle_dataset"],
                    path="games.json",
                )
            except Exception as e:
                reporter.log(f"⚠️ 單檔下載 games.json 失敗 ({e})，改為下載完整資料集...")
                downloaded = kagglehub.dataset_download(cfg["kaggle_dataset"])

            if os.path.isfile(downloaded):
                backup_file = downloaded
            else:
                backup_file = os.path.join(downloaded, "games.json")
                if not os.path.exists(backup_file):
                    json_files = [f for f in os.listdir(downloaded) if f.endswith(".json")]
                    if not json_files:
                        raise FileNotFoundError(f"在資料夾 {downloaded} 中找不到 JSON 檔案")
                    backup_file = os.path.join(downloaded, json_files[0])

            # 順便清理舊版本資料夾與所有 .csv
            removed_vers, removed_csvs, freed_mb = cleanup_kaggle_cache(backup_file)
            if removed_vers > 0 or removed_csvs > 0:
                reporter.log(
                    f"🧹 已清理 Kaggle 快取：刪除 {removed_vers} 個舊版本、"
                    f"{removed_csvs} 個 CSV 檔（釋放約 {freed_mb:.1f} MB）"
                )
        else:
            backup_file = local_backup_file
            reporter.update(
                step_code="STEP_A",
                step_title="步驟 A：讀取本機舊快取資料集（離線）",
                detail=f"正在讀取本機檔案 {os.path.basename(backup_file)}...",
                progress=0.2,
            )
            reporter.log(f"📂 正在直接讀取本機舊資料集：{backup_file}")

        reporter.update(detail="正在解析 JSON 並套用多條件篩選...", progress=0.5)
        t_json = time.perf_counter()
        with open(backup_file, "r", encoding="utf-8") as f:
            raw_backup = json.load(f)
        reporter.log(f"⏱️ JSON 解析完成，耗時 {time.perf_counter() - t_json:.1f}s")

        if reporter.stop_requested():
            raise InterruptedError()

        t_filter = time.perf_counter()
        qualified_items = [
            (appid_str, info)
            for appid_str, info in raw_backup.items()
            if should_include_game(
                appid_str,
                info,
                min_reviews=int(cfg["min_reviews"]),
                exclude_playtest=bool(cfg["exclude_playtest"]),
            )
        ]
        del raw_backup
        reporter.log(f"⏱️ 條件篩選完成，耗時 {time.perf_counter() - t_filter:.1f}s")

        target_items = qualified_items

        reporter.update(
            qualified_total=len(target_items),
            progress=1.0,
            detail=f"篩選完成：共 {len(target_items):,} 款符合條件（全部處理）",
        )
        reporter.log(f"篩選完成：共 {len(target_items):,} 款符合條件，本次全部處理。")

        if reporter.stop_requested():
            raise InterruptedError()

        # --- 步驟 B / C / D：同步 PICS（僅上網模式）與寫入 SQLite ---
        if len(target_items) > 0:
            expire_days = int(cfg["pics_expire_days"])
            chunk_size = int(cfg["chunk_size"])
            total_chunks = (len(target_items) + chunk_size - 1) // chunk_size

            if effective_online:
                reporter.update(
                    step_code="STEP_BC",
                    step_title="步驟 B/C/D：Steam PICS 同步與資料庫寫入",
                    detail=f"正在匿名連線至 Steam CM 伺服器（PICS 快取有效天數：{expire_days} 天）...",
                    progress=0.0,
                )
                reporter.log(f"正在匿名連線至 Steam CM 伺服器（PICS 快取有效天數設定：{expire_days} 天）...")
                client = SteamPICSClient()
                client.anonymous_login()
                reporter.log("Steam CM 匿名登入成功！開始執行批次同步任務。")

            batch_size = int(cfg["batch_size"])
            max_retries = int(cfg["max_retries"])
            batch_sleep = float(cfg["batch_sleep"])

            for chunk_idx, chunk_start in enumerate(range(0, len(target_items), chunk_size)):
                if reporter.stop_requested():
                    raise InterruptedError()

                chunk_t0 = time.time()
                chunk = target_items[chunk_start:chunk_start + chunk_size]
                chunk_num = chunk_idx + 1

                metrics_only_rows = []
                pending_pics_map = {}

                for appid_str, game_info in chunk:
                    cleaned = clean_backup_fields(appid_str, game_info)
                    appid = cleaned["appid"]
                    last_updated = pics_cache_dates.get(appid)
                    if effective_online and need_pics_update(last_updated, expire_days):
                        pending_pics_map[appid] = cleaned
                    elif last_updated is not None:
                        metrics_only_rows.append(cleaned)

                chunk_ids_to_fetch = list(pending_pics_map.keys())
                full_upsert_rows = []
                total_to_fetch = len(chunk_ids_to_fetch)

                if effective_online and total_to_fetch > 0:
                    reporter.update(
                        step_code="STEP_BC",
                        step_title=f"步驟 B/C：同步區塊 {chunk_num}/{total_chunks}",
                        detail=f"需從 Steam 讀取 {total_to_fetch} 款（快取門檻：{expire_days} 天）...",
                        progress=chunk_idx / total_chunks,
                    )
                    total_batches = (total_to_fetch + batch_size - 1) // batch_size
                    reporter.log(f"區塊 {chunk_num}/{total_chunks}：需透過 Steam PICS 讀取 {total_to_fetch} 款（共 {total_batches} 批）")

                    for batch_idx, i in enumerate(range(0, total_to_fetch, batch_size)):
                        if reporter.stop_requested():
                            raise InterruptedError()

                        batch_t0 = time.time()
                        batch_ids = chunk_ids_to_fetch[i:i + batch_size]
                        batch_num = batch_idx + 1
                        done_in_chunk = min(i + len(batch_ids), total_to_fetch)

                        overall_prog = (chunk_idx + (done_in_chunk / total_to_fetch)) / total_chunks
                        reporter.update(
                            progress=overall_prog,
                            detail=f"區塊 {chunk_num}/{total_chunks} ｜ 批次 {batch_num}/{total_batches} ({done_in_chunk}/{total_to_fetch})",
                        )

                        for attempt in range(1, max_retries + 1):
                            if reporter.stop_requested():
                                raise InterruptedError()

                            if not client.connected or not client.logged_on:
                                reporter.log("🔄 Steam CM 斷線，正在重新匿名登入...")
                                client = _safe_reconnect(reporter, client, wait_seconds=5)
                                if not client.connected or not client.logged_on:
                                    continue

                            try:
                                raw_pics = client.get_product_info(apps=batch_ids, timeout=30)
                            except Exception as e:
                                reporter.log(f"⚠️ Steam PICS 第 {attempt}/{max_retries} 次異常 ({e})，10 秒後重連...")
                                client = _safe_reconnect(reporter, client, wait_seconds=10)
                                continue

                            apps_dict = (raw_pics or {}).get("apps") or {}
                            valid_count = sum(
                                1 for app_id in batch_ids
                                if (apps_dict.get(app_id) or apps_dict.get(str(app_id)) or {}).get("common")
                            )

                            if valid_count == 0 and (len(batch_ids) >= 5 or attempt == 1):
                                reporter.log(f"⚠️ 第 {attempt}/{max_retries} 次未回傳 common（疑似限流），15 秒後重連...")
                                client = _safe_reconnect(reporter, client, wait_seconds=15)
                                continue

                            saved_games = 0
                            skipped_non_games = 0

                            for app_id in batch_ids:
                                base = pending_pics_map[app_id]
                                app_data = apps_dict.get(app_id) or apps_dict.get(str(app_id))
                                common = (app_data or {}).get("common") or {}

                                if not common:
                                    if pics_cache_dates.get(app_id):
                                        metrics_only_rows.append(base)
                                    continue

                                app_type = str(common.get("type") or "").strip().lower()
                                if app_type != "game":
                                    skipped_non_games += 1
                                    continue

                                pics = parse_app_data(
                                    app_id,
                                    app_data,
                                    fallback_name=base["name"],
                                    fallback_release_date=base["kaggle_release_date"],
                                )

                                full_upsert_rows.append((
                                    app_id,
                                    pics["name"],
                                    base["positive"],
                                    base["negative"],
                                    base["price_usd"],
                                    base["ccu"],
                                    base["score_rank"],
                                    pics["en_name"],
                                    pics["zh_name"],
                                    pics["release_date"],
                                    json.dumps(pics["store_tags"], ensure_ascii=False),
                                    json.dumps(pics["genres"], ensure_ascii=False),
                                    json.dumps(pics["languages"], ensure_ascii=False),
                                    pics["pics_updated_at"],
                                ))
                                pics_cache_dates[app_id] = pics["pics_updated_at"]
                                saved_games += 1

                            batch_elapsed = time.time() - batch_t0
                            reporter.log(
                                f"  ↳ 批次 {batch_num}/{total_batches} ({done_in_chunk}/{total_to_fetch}) "
                                f"| 收錄 {saved_games} 款（濾除 {skipped_non_games} 非遊戲）| {batch_elapsed:.1f}s"
                            )
                            break
                        else:
                            for app_id in batch_ids:
                                if pics_cache_dates.get(app_id):
                                    metrics_only_rows.append(pending_pics_map[app_id])
                            reporter.log(f"⚠️ 批次 {batch_num} 連續 {max_retries} 次失敗，已跳過未收錄項目。")

                        if reporter.sleep_interruptible(batch_sleep):
                            raise InterruptedError()
                elif effective_online:
                    reporter.log(f"區塊 {chunk_num}/{total_chunks} 皆在 {expire_days} 天有效期內，跳過 Steam 查詢。")

                # --- 步驟 D：寫入 SQLite ---
                reporter.update(
                    step_code="STEP_D",
                    step_title=f"步驟 D：寫入 SQLite（區塊 {chunk_num}/{total_chunks}）",
                    detail=f"正在提交 {len(metrics_only_rows)} 筆數值更新、{len(full_upsert_rows)} 筆完整資料...",
                    progress=(chunk_idx + 1) / total_chunks,
                )
                with conn:
                    if metrics_only_rows:
                        conn.executemany(UPDATE_METRICS_SQL, metrics_only_rows)
                    if full_upsert_rows:
                        conn.executemany(UPSERT_FULL_SQL, full_upsert_rows)

                reporter.inc("metrics_updated", len(metrics_only_rows))
                reporter.inc("full_upserted", len(full_upsert_rows))
                reporter.update(db_total=len(pics_cache_dates))

                chunk_elapsed = time.time() - chunk_t0
                reporter.log(
                    f"✅ 區塊 {chunk_num}/{total_chunks} 完成 ({chunk_elapsed:.1f}s) "
                    f"| 更新數值 {len(metrics_only_rows)}、完整寫入 {len(full_upsert_rows)} | 總庫存 {len(pics_cache_dates):,}"
                )

        # --- 步驟 E：自動補齊 0 評論遊戲（僅上網模式執行） ---
        if effective_online and cfg.get("backfill_zero_reviews") and not reporter.stop_requested():
            _backfill_missing_reviews(reporter, conn, cfg)
        elif not effective_online and cfg.get("backfill_zero_reviews"):
            reporter.log("⏭️ 離線使用本機舊資料模式，已略過步驟 E 線上補評論。")

        if reporter.stop_requested():
            raise InterruptedError()

        reporter.update(
            running=False,
            step_code="DONE",
            step_title="🎉 全部同步任務已完成",
            detail="所有資料皆已安全寫入資料庫，預覽列表已同步更新。",
            progress=1.0,
            finished_at=time.time(),
        )
        reporter.log("🎉 任務全部完成，已安全關閉資料庫連線！")

    except InterruptedError:
        reporter.update(
            running=False,
            step_code="STOPPED",
            step_title="⏹️ 已手動停止同步",
            detail="已完成的區塊與評論進度皆已安全保留在 SQLite 資料庫中。",
            finished_at=time.time(),
        )
        reporter.log("⏹️ 任務已手動停止並完成存檔。")

    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        reporter.update(
            running=False,
            step_code="ERROR",
            step_title="❌ 同步過程發生錯誤",
            detail=err_msg,
            error=err_msg,
            finished_at=time.time(),
        )
        reporter.log(f"❌ 發生異常：{err_msg}")

    finally:
        if client is not None:
            try:
                if client.logged_on:
                    client.logout()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if os.path.exists(STOP_FLAG_FILE):
            try:
                os.remove(STOP_FLAG_FILE)
            except OSError:
                pass


def main():
    cfg = dict(DEFAULT_CONFIG)
    if len(sys.argv) >= 2 and sys.argv[1].strip():
        user_cfg = json.loads(sys.argv[1])
        if isinstance(user_cfg, dict):
            cfg.update(user_cfg)
    run_pipeline(cfg)


if __name__ == "__main__":
    main()