import base64
import datetime
import glob
import gzip
import json
import math
import os
import random
import socket
import sqlite3
import ssl
import struct
import threading
import time
import urllib.request
import streamlit as st
import subprocess
import sys
import shutil

# ================= 預設設定區 =================
DEFAULT_CONFIG = {
    "kaggle_dataset": "fronkongames/steam-games-dataset",
    "db_file": "game_data/steam_games.db",
    "legacy_json_file": "games_filtered.json",
    "fetch_online": True,             # True = 上網更新抓取；False = 直接用本機舊資料（無舊資料則自動上網）
    "chunk_size": 1000,
    "min_reviews": 5,
    "exclude_playtest": True,
    "pics_expire_days": 30,           # PICS 資料超過幾天後重新抓取（預設 30 天）
    "max_retries": 3,
    "batch_size": 250,
    "batch_sleep": 0.1,
    "backfill_zero_reviews": True,
    "review_delay": 0.3,
    "review_commit_every": 20,
    "review_max_retries": 3,
}

# SQL 1：僅當 Kaggle 總評論數「嚴格大於」資料庫現有總數時才覆蓋，絕不被舊資料洗掉
UPDATE_METRICS_SQL = """
UPDATE steam_games
SET positive     = CASE WHEN (:positive + :negative) > (positive + negative) THEN :positive ELSE positive END,
    negative     = CASE WHEN (:positive + :negative) > (positive + negative) THEN :negative ELSE negative END,
    price_usd    = :price_usd,
    ccu          = :ccu,
    score_rank   = CASE WHEN (:positive + :negative) > (positive + negative) THEN :score_rank ELSE COALESCE(score_rank, 0.0) END,
    release_date = COALESCE(release_date, :kaggle_release_date)
WHERE appid = :appid;
"""

# SQL 2：完整寫入或覆蓋（同樣只允許總評論數變多時更新）
UPSERT_FULL_SQL = """
INSERT INTO steam_games (
    appid, name, positive, negative, price_usd, ccu, score_rank,
    en_name, zh_name, release_date, store_tags, genres, languages, pics_updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(appid) DO UPDATE SET
    name            = excluded.name,
    positive        = CASE WHEN (excluded.positive + excluded.negative) > (steam_games.positive + steam_games.negative) THEN excluded.positive ELSE steam_games.positive END,
    negative        = CASE WHEN (excluded.positive + excluded.negative) > (steam_games.positive + steam_games.negative) THEN excluded.negative ELSE steam_games.negative END,
    price_usd       = excluded.price_usd,
    ccu             = excluded.ccu,
    score_rank      = CASE WHEN (excluded.positive + excluded.negative) > (steam_games.positive + steam_games.negative) THEN excluded.score_rank ELSE COALESCE(steam_games.score_rank, 0.0) END,
    en_name         = excluded.en_name,
    zh_name         = excluded.zh_name,
    release_date    = COALESCE(excluded.release_date, steam_games.release_date),
    store_tags      = excluded.store_tags,
    genres          = excluded.genres,
    languages       = excluded.languages,
    pics_updated_at = excluded.pics_updated_at;
"""


# =====================================================================
#  零外部依賴純 Python Steam PICS 客戶端
#  直接透過 Steam WebSocket CM 協定查詢 PICS，完全不依賴 steam / protobuf
# =====================================================================

def _encode_varint(value: int) -> bytes:
    if value < 0:
        value += (1 << 64)
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise EOFError("Truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb_fixed64(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 1) + struct.pack("<Q", value)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _parse_pb_fields(buf: bytes):
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _decode_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > n:
                raise EOFError("Truncated fixed64")
            val = struct.unpack("<Q", buf[pos:pos + 8])[0]
            pos += 8
            yield field_num, wire_type, val
        elif wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            if pos + length > n:
                raise EOFError("Truncated bytes")
            val = buf[pos:pos + length]
            pos += length
            yield field_num, wire_type, val
        elif wire_type == 5:
            if pos + 4 > n:
                raise EOFError("Truncated fixed32")
            val = struct.unpack("<I", buf[pos:pos + 4])[0]
            pos += 4
            yield field_num, wire_type, val
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def parse_vdf_text(text: str) -> dict:
    """解析 Steam PICS 回傳的 Valve KeyValues (VDF) 文字資料"""
    n = len(text)

    def skip_ws_and_comments(idx: int) -> int:
        while idx < n:
            ch = text[idx]
            if ch in (" ", "\t", "\r", "\n", "\x00"):
                idx += 1
            elif ch == "/" and idx + 1 < n and text[idx + 1] == "/":
                nl = text.find("\n", idx + 2)
                if nl == -1:
                    return n
                idx = nl + 1
            else:
                break
        return idx

    def read_token(idx: int):
        idx = skip_ws_and_comments(idx)
        if idx >= n:
            return None, idx
        ch = text[idx]
        if ch in ("{", "}"):
            return ch, idx + 1
        if ch == '"':
            idx += 1
            chars = []
            while idx < n:
                c = text[idx]
                if c == "\\":
                    idx += 1
                    if idx < n:
                        esc = text[idx]
                        if esc == "n":
                            chars.append("\n")
                        elif esc == "t":
                            chars.append("\t")
                        else:
                            chars.append(esc)
                        idx += 1
                elif c == '"':
                    idx += 1
                    break
                else:
                    chars.append(c)
                    idx += 1
            return "".join(chars), idx
        else:
            start = idx
            while idx < n and text[idx] not in (" ", "\t", "\r", "\n", "{", "}", '"', "\x00"):
                idx += 1
            return text[start:idx], idx

    def parse_object(idx: int) -> tuple[dict, int]:
        obj = {}
        while True:
            tok, idx = read_token(idx)
            if tok is None or tok == "}":
                return obj, idx
            key = tok
            val_tok, idx = read_token(idx)
            if val_tok is None:
                return obj, idx
            if val_tok == "{":
                sub_obj, idx = parse_object(idx)
                obj[key] = sub_obj
            elif val_tok != "}":
                obj[key] = val_tok
        return obj, idx

    root, _ = parse_object(0)
    return root


class _RawWebSocket:
    """基於 Python 內建 socket + ssl 的輕量級 RFC-6455 WebSocket 客戶端"""

    def __init__(self, endpoint: str, path: str = "/cmsocket/", timeout: float = 15.0):
        if ":" in endpoint:
            host, port_str = endpoint.rsplit(":", 1)
            port = int(port_str)
        else:
            host, port = endpoint, 443

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        self.sock.settimeout(timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {endpoint}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: Mozilla/5.0\r\n"
            f"\r\n"
        ).encode("ascii")
        self.sock.sendall(req)

        resp_buf = bytearray()
        while b"\r\n\r\n" not in resp_buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed prematurely")
            resp_buf.extend(chunk)
            if len(resp_buf) > 16384:
                raise ConnectionError("WebSocket handshake header too large")

        status_line = resp_buf.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if " 101 " not in status_line:
            raise ConnectionError(f"WebSocket upgrade failed: {status_line}")

        extra_idx = resp_buf.index(b"\r\n\r\n") + 4
        self._leftover = bytes(resp_buf[extra_idx:])

    def _recv_exact(self, num_bytes: int) -> bytes:
        out = bytearray()
        if self._leftover:
            take = min(num_bytes, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < num_bytes:
            chunk = self.sock.recv(num_bytes - len(out))
            if not chunk:
                raise ConnectionError("WebSocket connection closed by remote host")
            out.extend(chunk)
        return bytes(out)

    def send_frame(self, opcode: int, payload: bytes):
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_binary(self, payload: bytes):
        self.send_frame(0x02, payload)

    def recv_binary(self) -> bytes:
        fragments = bytearray()
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F

            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]

            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x08:  # Close
                raise ConnectionError("Steam CM sent WebSocket close frame")
            if opcode == 0x09:  # Ping -> Pong
                self.send_frame(0x0A, payload)
                continue
            if opcode == 0x0A:  # Pong
                continue
            if opcode in (0x01, 0x02, 0x00):
                fragments.extend(payload)
                if fin:
                    return bytes(fragments)

    def close(self):
        try:
            self.send_frame(0x08, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class SteamPICSClient:
    """純 Python Steam CM 匿名客戶端，專責高速批次查詢 PICS ProductInfo"""

    PROTO_MASK = 0x80000000
    EMSG_MULTI = 1
    EMSG_CLIENT_LOGON = 5514
    EMSG_CLIENT_LOGON_RESPONSE = 751
    EMSG_CLIENT_PICS_PRODUCT_INFO_REQUEST = 8903
    EMSG_CLIENT_PICS_PRODUCT_INFO_RESPONSE = 8904
    # Universe=1 (Public), AccountType=10 (k_EAccountTypeAnonUser), Instance=0, AccountID=0
    ANON_STEAMID = (1 << 56) | (10 << 52)

    def __init__(self):
        self._ws: _RawWebSocket | None = None
        self.connected = False
        self.logged_on = False
        self.steam_id = self.ANON_STEAMID
        self.session_id = 0

    def _fetch_cm_endpoints(self) -> list[str]:
        url = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v0001/?format=json&cellid=0"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            servers = (data.get("response") or {}).get("serverlist") or []
            ws_servers = [
                s for s in servers
                if s.get("type") == "websockets" and s.get("endpoint")
            ]
            global_ws = [s for s in ws_servers if s.get("realm") == "steamglobal"]
            pool = global_ws if global_ws else ws_servers
            pool.sort(key=lambda s: float(s.get("wtd_load") or s.get("load") or 50))
            top = [s["endpoint"] for s in pool[:12]]
            random.shuffle(top)
            if top:
                return top
        except Exception:
            pass
        return [
            "ext1-sea1.steamserver.net:27019",
            "ext2-sea1.steamserver.net:27019",
            "cmp1-iad1.steamserver.net:27019",
        ]

    def _send_proto(self, emsg: int, body: bytes):
        if self._ws is None:
            raise ConnectionError("Not connected to Steam CM")
        hdr = _pb_fixed64(1, self.steam_id)
        if self.session_id:
            hdr += _pb_varint(2, self.session_id)
        packet = struct.pack("<II", emsg | self.PROTO_MASK, len(hdr)) + hdr + body
        self._ws.send_binary(packet)

    def _unpack_packets(self, raw_packet: bytes):
        if len(raw_packet) < 8:
            return
        raw_emsg, hdr_len = struct.unpack("<II", raw_packet[:8])
        emsg = raw_emsg & ~self.PROTO_MASK
        hdr_bytes = raw_packet[8:8 + hdr_len]
        body = raw_packet[8 + hdr_len:]

        if emsg == self.EMSG_MULTI:
            size_unzipped = 0
            msg_body = b""
            for fnum, wtype, val in _parse_pb_fields(body):
                if fnum == 1:
                    size_unzipped = val
                elif fnum == 2 and wtype == 2:
                    msg_body = val
            if size_unzipped > 0 and msg_body:
                msg_body = gzip.decompress(msg_body)
            pos = 0
            while pos + 4 <= len(msg_body):
                sub_len = struct.unpack("<I", msg_body[pos:pos + 4])[0]
                pos += 4
                sub_pkt = msg_body[pos:pos + sub_len]
                pos += sub_len
                yield from self._unpack_packets(sub_pkt)
        else:
            yield emsg, hdr_bytes, body

    def _recv_packets(self):
        if self._ws is None:
            raise ConnectionError("Not connected to Steam CM")
        raw_frame = self._ws.recv_binary()
        yield from self._unpack_packets(raw_frame)

    def anonymous_login(self, timeout: float = 20.0):
        self.logout()
        endpoints = self._fetch_cm_endpoints()
        last_err = None

        for ep in endpoints[:5]:
            try:
                self._ws = _RawWebSocket(ep, timeout=timeout)
                self.connected = True
                self.steam_id = self.ANON_STEAMID
                self.session_id = 0

                logon_body = (
                    _pb_varint(1, 65580)                     # protocol_version
                    + _pb_varint(3, 0)                       # cell_id
                    + _pb_varint(5, 1771)                    # client_package_version
                    + _pb_bytes(6, b"english")               # client_language
                    + _pb_varint(7, 16)                      # client_os_type (Win10)
                )
                self._send_proto(self.EMSG_CLIENT_LOGON, logon_body)

                deadline = time.time() + timeout
                while time.time() < deadline:
                    for emsg, hdr_bytes, body in self._recv_packets():
                        if emsg == self.EMSG_CLIENT_LOGON_RESPONSE:
                            for fnum, _, val in _parse_pb_fields(hdr_bytes):
                                if fnum == 1:
                                    self.steam_id = val
                                elif fnum == 2:
                                    self.session_id = val
                            eresult = 2
                            for fnum, _, val in _parse_pb_fields(body):
                                if fnum == 1:
                                    eresult = val
                                    break
                            if eresult != 1:
                                raise RuntimeError(f"Steam 匿名登入被拒絕 (EResult={eresult})")
                            self.logged_on = True
                            return
                raise TimeoutError("等待 Steam 匿名登入回應逾時")
            except Exception as e:
                last_err = e
                self.logout()

        raise ConnectionError(f"無法連線至 Steam CM 伺服器：{last_err}")

    def _fetch_http_appinfo(self, http_host: str, appid: int, sha_hex: str, timeout: float = 15.0) -> dict:
        url = f"https://{http_host}/appinfo/{appid}/sha/{sha_hex}.txt.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = gzip.decompress(resp.read())
        vdf_text = raw.rstrip(b"\x00").decode("utf-8", errors="replace")
        parsed = parse_vdf_text(vdf_text)
        return parsed.get("appinfo") if isinstance(parsed.get("appinfo"), dict) else parsed

    def get_product_info(self, apps: list[int], timeout: float = 30.0) -> dict:
        if not self.connected or not self.logged_on or self._ws is None:
            raise ConnectionError("SteamPICSClient 尚未登入")

        self._ws.sock.settimeout(timeout)
        req_parts = [_pb_bytes(2, _pb_varint(1, int(aid))) for aid in apps]
        self._send_proto(self.EMSG_CLIENT_PICS_PRODUCT_INFO_REQUEST, b"".join(req_parts))

        apps_out: dict[int, dict] = {}
        pending_http: list[tuple[int, str]] = []
        http_host = ""
        deadline = time.time() + timeout

        while time.time() < deadline:
            for emsg, _, body in self._recv_packets():
                if emsg != self.EMSG_CLIENT_PICS_PRODUCT_INFO_RESPONSE:
                    continue

                response_pending = False
                for fnum, wtype, val in _parse_pb_fields(body):
                    if fnum == 1 and wtype == 2:
                        appid = None
                        vdf_bytes = b""
                        sha_bytes = b""
                        for af, aw, aval in _parse_pb_fields(val):
                            if af == 1:
                                appid = int(aval)
                            elif af == 4 and aw == 2:
                                sha_bytes = aval
                            elif af == 5 and aw == 2:
                                vdf_bytes = aval
                        if appid is not None:
                            if vdf_bytes:
                                vdf_text = vdf_bytes.rstrip(b"\x00").decode("utf-8", errors="replace")
                                parsed = parse_vdf_text(vdf_text)
                                app_dict = parsed.get("appinfo") if isinstance(parsed.get("appinfo"), dict) else parsed
                                apps_out[appid] = app_dict
                            elif sha_bytes:
                                pending_http.append((appid, sha_bytes.hex()))
                            else:
                                apps_out[appid] = {}
                    elif fnum == 6:
                        response_pending = bool(val)
                    elif fnum == 8 and wtype == 2:
                        http_host = val.decode("utf-8", errors="ignore").strip()

                if not response_pending:
                    if http_host and pending_http:
                        for appid, sha_hex in pending_http:
                            try:
                                apps_out[appid] = self._fetch_http_appinfo(http_host, appid, sha_hex, timeout=15.0)
                            except Exception:
                                apps_out[appid] = {}
                    return {"apps": apps_out}

        raise TimeoutError("讀取 Steam PICS 資料逾時")

    def logout(self):
        self.connected = False
        self.logged_on = False
        if self._ws is not None:
            self._ws.close()
            self._ws = None


def find_local_kaggle_json(kaggle_dataset: str) -> str | None:
    """尋找本機已下載過的 Kaggle 資料集 JSON 快取檔（不觸發網路下載）"""
    if os.path.exists("games.json"):
        return os.path.abspath("games.json")

    slug_parts = kaggle_dataset.split("/")
    if len(slug_parts) == 2:
        owner, ds_name = slug_parts
        home = os.path.expanduser("~")
        patterns = [
            os.path.join(home, ".cache", "kagglehub", "datasets", owner, ds_name, "versions", "*", "games.json"),
            os.path.join(home, ".cache", "kagglehub", "datasets", owner, ds_name, "versions", "*", "*.json"),
        ]
        for pat in patterns:
            matches = sorted(glob.glob(pat))
            if matches:
                return matches[-1]
    return None
def cleanup_kaggle_cache(keep_json_path: str) -> tuple[int, int, float]:
    """
    清理 kagglehub 快取：
    1. 刪除同一資料集下，除了目前版本以外的所有舊版本資料夾與標記檔
    2. 刪除目前版本資料夾內所有用不到的 .csv 檔案
    回傳：(刪除的舊版本數, 刪除的 CSV 數, 釋放空間 MB)
    """
    removed_versions = 0
    removed_csvs = 0
    freed_bytes = 0

    def _dir_size(path: str) -> int:
        total = 0
        for root, _, files in os.walk(path):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    total += os.path.getsize(fp)
                except OSError:
                    pass
        return total

    current_ver_dir = os.path.dirname(os.path.abspath(keep_json_path))
    current_ver_name = os.path.basename(current_ver_dir)
    versions_dir = os.path.dirname(current_ver_dir)

    # 安全防呆：只清理 kagglehub 的 versions 目錄
    if os.path.basename(versions_dir) == "versions" and os.path.isdir(versions_dir):
        keep_markers = {current_ver_name, f"{current_ver_name}.complete"}
        for entry in os.listdir(versions_dir):
            if entry in keep_markers:
                continue
            entry_path = os.path.join(versions_dir, entry)
            try:
                if os.path.isdir(entry_path):
                    freed_bytes += _dir_size(entry_path)
                    shutil.rmtree(entry_path)
                    removed_versions += 1
                elif os.path.isfile(entry_path):
                    freed_bytes += os.path.getsize(entry_path)
                    os.remove(entry_path)
            except OSError:
                pass

    # 刪除目前版本資料夾內所有 .csv 檔案（包含以前整包下載遺留的）
    if os.path.isdir(current_ver_dir):
        for root, _, files in os.walk(current_ver_dir):
            for fn in files:
                if fn.lower().endswith(".csv"):
                    fp = os.path.join(root, fn)
                    try:
                        freed_bytes += os.path.getsize(fp)
                        os.remove(fp)
                        removed_csvs += 1
                    except OSError:
                        pass

    return removed_versions, removed_csvs, freed_bytes / (1024 * 1024)

def init_db(filepath: str) -> sqlite3.Connection:
    """建立連線、防鎖死設定、資料表與索引（check_same_thread=False 供背景執行緒使用）"""
    conn = sqlite3.connect(filepath, timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")

    conn.executescript("""
    CREATE TABLE IF NOT EXISTS steam_games (
        appid           INTEGER PRIMARY KEY,
        name            TEXT    NOT NULL,
        positive        INTEGER NOT NULL DEFAULT 0,
        negative        INTEGER NOT NULL DEFAULT 0,
        price_usd       REAL,
        ccu             INTEGER NOT NULL DEFAULT 0,
        score_rank      REAL    NOT NULL DEFAULT 0.0,
        en_name         TEXT    NOT NULL,
        zh_name         TEXT    NOT NULL,
        release_date    TEXT,
        store_tags      TEXT    NOT NULL DEFAULT '[]',
        genres          TEXT    NOT NULL DEFAULT '[]',
        languages       TEXT    NOT NULL DEFAULT '[]',
        pics_updated_at TEXT    NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_steam_games_score_rank   ON steam_games (score_rank DESC);
    CREATE INDEX IF NOT EXISTS idx_steam_games_ccu          ON steam_games (ccu DESC);
    CREATE INDEX IF NOT EXISTS idx_steam_games_release_date ON steam_games (release_date DESC);
    """)

    if conn.execute("SELECT 1 FROM steam_games WHERE score_rank IS NULL LIMIT 1;").fetchone() is not None:
        conn.execute("UPDATE steam_games SET score_rank = 0.0 WHERE score_rank IS NULL;")
    #conn.execute("UPDATE steam_games SET score_rank = 0.0 WHERE score_rank IS NULL;")
    conn.commit()
    return conn


def load_pics_cache_dates(conn: sqlite3.Connection) -> dict[int, str]:
    cur = conn.execute("SELECT appid, pics_updated_at FROM steam_games;")
    return {row[0]: row[1] for row in cur.fetchall()}


def need_pics_update(last_date_str: str | None, expire_days: int = 30) -> bool:
    if not last_date_str:
        return True
    if expire_days <= 0:
        return True
    try:
        last_date = datetime.date.fromisoformat(last_date_str)
        return (datetime.date.today() - last_date).days >= expire_days
    except ValueError:
        return True


def should_include_game(appid_str: str, game_info: dict, min_reviews: int, exclude_playtest: bool) -> bool:
    if not str(appid_str).isdigit():
        return False

    name = (game_info.get("name") or "").strip()
    if not name:
        return False

    if exclude_playtest and "playtest" in name.lower():
        return False

    total_reviews = int(game_info.get("positive") or 0) + int(game_info.get("negative") or 0)
    recommendations = int(game_info.get("recommendations") or 0)
    peak_ccu = int(game_info.get("peak_ccu") or 0)
    metacritic = int(game_info.get("metacritic_score") or 0)

    owners_raw = str(game_info.get("estimated_owners") or "0").split("-")[0].strip()
    owners_min = int(owners_raw) if owners_raw.isdigit() else 0

    return (
        total_reviews >= min_reviews
        or recommendations >= min_reviews
        or peak_ccu > 0
        or metacritic > 0
        or owners_min > 0
    )


def calc_steamdb_score(positive: int, negative: int) -> float:
    total = positive + negative
    if total == 0:
        return 0.0
    ratio = positive / total
    score = ratio - (ratio - 0.5) * (2 ** (-math.log10(total + 1)))
    return round(score * 100, 2)


def parse_unix_ts(ts) -> str | None:
    if ts and str(ts).isdigit() and int(ts) > 0:
        return datetime.datetime.fromtimestamp(
            int(ts), tz=datetime.timezone.utc
        ).strftime("%Y-%m-%d")
    return None


def parse_kaggle_date(date_str) -> str | None:
    if not date_str or not isinstance(date_str, str):
        return None
    s = date_str.strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b, %Y", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def clean_backup_fields(appid_str: str, game_info: dict) -> dict:
    price_raw = game_info.get("price")
    try:
        price_usd = round(float(price_raw), 2) if price_raw not in (None, "") else None
    except (ValueError, TypeError):
        price_usd = None

    positive = int(game_info.get("positive") or 0)
    negative = int(game_info.get("negative") or 0)
    score_rank = calc_steamdb_score(positive, negative)

    return {
        "appid": int(appid_str),
        "name": (game_info.get("name") or "").strip(),
        "positive": positive,
        "negative": negative,
        "price_usd": price_usd,
        "ccu": int(game_info.get("peak_ccu") or 0),
        "score_rank": score_rank,
        "kaggle_release_date": parse_kaggle_date(game_info.get("release_date")),
    }


def parse_app_data(app_id: int, app_data: dict, fallback_name: str, fallback_release_date: str | None = None) -> dict:
    today_str = datetime.date.today().isoformat()
    common = (app_data or {}).get("common") or {}
    fallback = (fallback_name or "").strip()

    default_name = (common.get("name") or "").strip() or fallback
    localized = common.get("name_localized") or {}

    en_name = (localized.get("english") or "").strip() or default_name
    zh_name = (
        (localized.get("tchinese") or "").strip()
        or (localized.get("schinese") or "").strip()
        or default_name
    )

    release_date = (
        parse_unix_ts(common.get("steam_release_date"))
        or parse_unix_ts(common.get("original_release_date"))
        or fallback_release_date
    )

    raw_tags = common.get("store_tags") or {}
    if isinstance(raw_tags, dict):
        sorted_tags = sorted(
            raw_tags.items(),
            key=lambda x: int(x[0]) if str(x[0]).isdigit() else 999
        )
        store_tags = [int(v) for _, v in sorted_tags if str(v).isdigit()][:10]
    else:
        store_tags = []

    raw_genres = common.get("genres") or {}
    genres = [int(v) for v in raw_genres.values() if str(v).isdigit()]

    raw_langs = common.get("supported_languages") or {}
    languages = [
        lang for lang, info in raw_langs.items()
        if isinstance(info, dict)
        and str(info.get("supported")).lower() in ("true", "1")
    ]

    return {
        "appid": app_id,
        "name": default_name,
        "en_name": en_name,
        "zh_name": zh_name,
        "release_date": release_date,
        "store_tags": store_tags,
        "genres": genres,
        "languages": languages,
        "pics_updated_at": today_str,
    }

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATUS_FILE = os.path.join(BASE_DIR, "system_data/sync_status.json")
STOP_FLAG_FILE = os.path.join(BASE_DIR, "system_data/sync_stop.flag")
CLI_ERR_LOG_FILE = os.path.join(BASE_DIR, "system_data/sync_cli_err.log")

'''
STATUS_FILE = "system_data/sync_status.json"
STOP_FLAG_FILE = "system_data/sync_stop.flag"
CLI_ERR_LOG_FILE = "system_data/sync_cli_err.log"
'''

def write_status_atomic(state: dict, status_file: str = STATUS_FILE):
    tmp_path = f"{status_file}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)

    for _ in range(5):
        try:
            os.replace(tmp_path, status_file)
            return
        except PermissionError:
            time.sleep(0.02)

    try:
        os.replace(tmp_path, status_file)
    except OSError:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class SyncManager:
    """
    背景同步子行程管理員（獨立 Python Process）：
    - 透過 subprocess.Popen 啟動 sync_cli.py，完全不與 Streamlit 共用 GIL。
    - 進度與 log 由 sync_cli.py 寫入 sync_status.json，前台透過 get_snapshot() 讀取。
    - 停止指令透過建立 sync_stop.flag 通知子行程安全存檔結束。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._default_state = {
            "running": False,
            "step_code": "IDLE",
            "step_title": "尚未啟動（待機中）",
            "detail": "點擊「🚀 開始背景同步」即可在背景執行資料更新，期間可自由切換分頁瀏覽遊戲。",
            "progress": 0.0,
            "started_at": None,
            "finished_at": None,
            "db_total": 0,
            "qualified_total": 0,
            "metrics_updated": 0,
            "full_upserted": 0,
            "reviews_backfilled": 0,
            "zero_confirmed": 0,
            "error": None,
            "logs": [],
        }
        self._last_snap = dict(self._default_state)

    def _read_cli_error_tail(self) -> str:
        if not os.path.exists(CLI_ERR_LOG_FILE):
            return ""
        try:
            with open(CLI_ERR_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                text = f.read().strip()
            return text[-800:] if len(text) > 800 else text
        except OSError:
            return ""

    def get_snapshot(self) -> dict:
        with self._lock:
            proc_running = self._proc is not None and self._proc.poll() is None
            exit_code = self._proc.returncode if (self._proc is not None and not proc_running) else None
            fallback = dict(self._last_snap)
            fallback["logs"] = list(self._last_snap.get("logs") or [])

        snap = fallback
        if os.path.exists(STATUS_FILE):
            try:
                with open(STATUS_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    snap = dict(self._default_state)
                    snap.update(loaded)
                    snap["logs"] = list(loaded.get("logs") or [])
            except (OSError, json.JSONDecodeError):
                # 子行程剛好在替換檔案時沿用上一筆狀態，避免畫面閃回 IDLE
                pass

        # 若子行程已意外結束但狀態檔仍停在 running=True，立即回報錯誤並修正狀態
        if snap.get("running") and not proc_running:
            snap["running"] = False
            snap["finished_at"] = snap.get("finished_at") or time.time()
            err_tail = self._read_cli_error_tail()
            detail = f"子行程已提前結束（exit code: {exit_code}）"
            if err_tail:
                detail += f"\n{err_tail}"
            snap["step_code"] = "ERROR"
            snap["step_title"] = "❌ 同步子行程異常結束"
            snap["detail"] = detail
            snap["error"] = detail

        with self._lock:
            self._last_snap = dict(snap)
            self._last_snap["logs"] = list(snap.get("logs") or [])

        return snap

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self, user_cfg: dict | None = None) -> bool:
        if self.is_running():
            return False

        cfg = dict(DEFAULT_CONFIG)
        if user_cfg:
            cfg.update(user_cfg)

        if os.path.exists(STOP_FLAG_FILE):
            try:
                os.remove(STOP_FLAG_FILE)
            except OSError:
                pass

        init_state = dict(self._default_state)
        init_state.update({
            "running": True,
            "step_code": "INIT",
            "step_title": "初始化 SQLite 資料庫",
            "detail": "正在啟動獨立同步子行程...",
            "progress": 0.02,
            "started_at": time.time(),
        })
        write_status_atomic(init_state)

        with self._lock:
            self._last_snap = dict(init_state)

        cli_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_cli.py")
        try:
            # 使用 ASCII 轉義避免不同系統命令列編碼問題，並把 stderr 導向 log 方便排錯
            with open(CLI_ERR_LOG_FILE, "w", encoding="utf-8") as err_f:
                proc = subprocess.Popen(
                    [sys.executable, cli_path, json.dumps(cfg)],
                    cwd=os.getcwd(),
                    stdout=subprocess.DEVNULL,
                    stderr=err_f,
                )
            with self._lock:
                self._proc = proc
            return True
        except Exception as e:
            init_state.update({
                "running": False,
                "step_code": "ERROR",
                "step_title": "❌ 無法啟動同步子行程",
                "detail": f"{type(e).__name__}: {e}",
                "error": f"{type(e).__name__}: {e}",
                "finished_at": time.time(),
            })
            write_status_atomic(init_state)
            with self._lock:
                self._last_snap = dict(init_state)
            return False

    def stop(self):
        if not self.is_running():
            return
        try:
            with open(STOP_FLAG_FILE, "w", encoding="utf-8") as f:
                f.write("stop")
        except OSError:
            pass


@st.cache_resource
def get_sync_manager() -> SyncManager:
    """全應用程式共用的單例背景同步管理員，切換分頁或重繪都不會中斷子行程"""
    return SyncManager()