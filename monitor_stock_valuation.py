import argparse
import hashlib
import html as html_lib
import json
import logging
import math
import os
import re
import sqlite3
import smtplib
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

import akshare as ak
import pandas as pd
import requests
import yaml

EXIT_OK = 0
EXIT_LOCK_BUSY = 2
EXIT_EMAIL_FAILED = 3
MAX_PRICE_REFERENCE_DEVIATION = 0.15  # 跨源与最近历史收盘价最大允许相对偏差（15%：A股主板涨跌停±10%，预留5%兼容除权除息与跨日波动）
DEFAULT_SMTP_TIMEOUT_SECONDS = 15
STOCK_BASIC_CACHE_MAX_AGE_DAYS = 90  # 基础代码表本地缓存最大有效期（天），超期不再用于名称校验


@dataclass
class SymbolRecord:
    symbol_code: str
    display_name: str
    is_deduplicated: bool = False


@dataclass
class IndexThermometer:
    index_code: str
    index_name: str
    close_price: Optional[float]
    pe_ttm: Optional[float]
    pe_percentile: Optional[float]
    dividend_yield: Optional[float]
    temperature: Optional[float]
    status_badge: str
    status_color: str
    status_bg: str
    guidance: str
    is_cached: bool = False
    updated_at: Optional[str] = None
    close_updated_at: Optional[str] = None
    pe_updated_at: Optional[str] = None
    div_updated_at: Optional[str] = None
    pe_is_cached: bool = False
    div_is_cached: bool = False
    data_date: Optional[str] = None


class ConfigError(Exception):
    pass


class LockBusyError(RuntimeError):
    pass


class RunLock:
    """跨平台非阻塞文件锁，防止并发运行抢占 SQLite 与输出文件。"""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fh = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(" ")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise LockBusyError(f"Another stock-monitor instance holds lock {self.lock_path}: {exc}") from exc

        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"pid={os.getpid()} started_at={datetime.now().isoformat(timespec='seconds')}\n")
            fh.flush()
        except OSError:
            pass
        self._fh = fh
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None


def compute_email_fingerprint(report_date: str, candidate_codes: list[str], strategy_mode: str) -> str:
    payload = f"{report_date}|{strategy_mode}|{','.join(sorted(set(candidate_codes)))}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def load_email_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("Failed to read email state %s: %s", state_path, exc)
        return {}


def save_email_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def should_skip_email_for_state(
    state: dict,
    fingerprint: str,
    force_email: bool = False,
) -> tuple[bool, Optional[str]]:
    """
    校验发信幂等状态：
    - 若上一轮同指纹已标记 sent，跳过重发；
    - 若上一轮同指纹停留在 pending（可能发信后立刻崩溃），为防重复发送同样跳过并给出明确提示（--force-email 可强制重发）。
    """
    if force_email:
        return False, None
    if state.get("last_sent_fingerprint") == fingerprint:
        return True, f"sent ({fingerprint})"
    if state.get("status") == "pending" and state.get("pending_fingerprint") == fingerprint:
        return True, f"pending_interrupted ({fingerprint})"
    return False, None


def mark_email_pending(
    state_path: Path,
    existing_state: dict,
    fingerprint: str,
    report_date: str,
    strategy_mode: str,
    candidate_codes: list[str],
) -> dict:
    updated = dict(existing_state)
    updated.update(
        {
            "status": "pending",
            "pending_fingerprint": fingerprint,
            "pending_started_at": datetime.now().isoformat(timespec="seconds"),
            "report_date": report_date,
            "strategy_mode": strategy_mode,
            "candidates": sorted(candidate_codes),
            "candidate_count": len(candidate_codes),
        }
    )
    save_email_state(state_path, updated)
    return updated


def mark_email_sent(
    state_path: Path,
    existing_state: dict,
    fingerprint: str,
    report_date: str,
    strategy_mode: str,
    candidate_codes: list[str],
) -> dict:
    updated = dict(existing_state)
    updated.update(
        {
            "status": "sent",
            "last_sent_fingerprint": fingerprint,
            "pending_fingerprint": None,
            "last_error": None,
            "report_date": report_date,
            "strategy_mode": strategy_mode,
            "candidates": sorted(candidate_codes),
            "candidate_count": len(candidate_codes),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    )
    save_email_state(state_path, updated)
    return updated


def mark_email_failed(
    state_path: Path,
    existing_state: dict,
    fingerprint: str,
    error_text: str,
) -> dict:
    updated = dict(existing_state)
    updated.update(
        {
            "status": "failed",
            "failed_fingerprint": fingerprint,
            "pending_fingerprint": None,
            "last_error": error_text,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    )
    save_email_state(state_path, updated)
    return updated


logger = logging.getLogger(__name__)


def load_config(config_path: Path) -> dict:
    with config_path.open("r", encoding="utf-8") as fh:
        config = yaml.safe_load(fh) or {}
    required = ["akshare", "paths", "alerts"]
    for key in required:
        if key not in config:
            raise ConfigError(f"Missing config section: {key}")

    config_dir = config_path.resolve().parent
    paths = config.get("paths") or {}
    for key in ["data_dir", "output_dir"]:
        if key not in paths or not paths[key]:
            raise ConfigError(f"Missing paths.{key} in config")
        raw_path = Path(str(paths[key]))
        if not raw_path.is_absolute():
            paths[key] = str((config_dir / raw_path).resolve())

    email_cfg = config.setdefault("email", {})
    addr_env = email_cfg.get("address_env", "STOCK_MONITOR_EMAIL_ADDR")
    if addr_env:
        env_addr = os.environ.get(addr_env, "").strip()
        if env_addr:
            email_cfg.setdefault("username", env_addr)
            email_cfg.setdefault("from_addr", env_addr)
            email_cfg.setdefault("to_addrs", [env_addr])

    to_env = email_cfg.get("to_addrs_env", "STOCK_MONITOR_EMAIL_TO")
    if to_env:
        env_to = os.environ.get(to_env, "").strip()
        if env_to:
            email_cfg["to_addrs"] = [item.strip() for item in env_to.split(",") if item.strip()]

    if isinstance(email_cfg.get("to_addrs"), str):
        email_cfg["to_addrs"] = [item.strip() for item in email_cfg["to_addrs"].split(",") if item.strip()]

    password_env = email_cfg.get("password_env")
    if password_env:
        env_password = os.environ.get(password_env)
        if env_password:
            email_cfg["password"] = env_password

    return config


def validate_config(config: dict, skip_email: bool) -> None:
    alerts_cfg = config.get("alerts") or {}
    try:
        threshold = float(alerts_cfg.get("percentile_threshold", 0.2))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid alerts.percentile_threshold: {exc}") from exc
    if not (0 < threshold < 1):
        raise ConfigError(f"alerts.percentile_threshold must be between 0 and 1, got {threshold}")

    try:
        lookback_years = int(alerts_cfg.get("lookback_years", 10))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid alerts.lookback_years: {exc}") from exc
    if lookback_years < 1:
        raise ConfigError(f"alerts.lookback_years must be >= 1, got {lookback_years}")

    strategy_cfg = config.get("strategy") or {}
    try:
        div_threshold = float(strategy_cfg.get("dividend_yield_threshold", 0.045))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid strategy.dividend_yield_threshold: {exc}") from exc
    if not (0 < div_threshold < 1):
        raise ConfigError(f"strategy.dividend_yield_threshold must be between 0 and 1, got {div_threshold}")

    strategy_mode = str(strategy_cfg.get("mode", "strict")).strip().lower() or "strict"
    if strategy_mode not in {"strict", "loose"}:
        raise ConfigError(f"Unsupported strategy.mode: {strategy_mode}")

    email_cfg = config.get("email") or {}
    if bool(email_cfg.get("enabled", False)) and not skip_email:
        addr_env = email_cfg.get("address_env", "STOCK_MONITOR_EMAIL_ADDR")
        to_env = email_cfg.get("to_addrs_env", "STOCK_MONITOR_EMAIL_TO")
        pwd_env = email_cfg.get("password_env", "STOCK_MONITOR_EMAIL_PASSWORD")
        required_keys = ["smtp_host", "smtp_port", "username", "password", "from_addr", "to_addrs"]
        missing = [key for key in required_keys if not email_cfg.get(key)]
        if not isinstance(email_cfg.get("to_addrs"), list) or not email_cfg.get("to_addrs"):
            if "to_addrs" not in missing:
                missing.append("to_addrs")
        if missing:
            missing_envs: list[str] = []
            if ("username" in missing or "from_addr" in missing) and addr_env:
                missing_envs.append(str(addr_env))
            if "to_addrs" in missing and addr_env and str(addr_env) not in missing_envs:
                missing_envs.append(f"{addr_env}(或 {to_env})")
            if "password" in missing and pwd_env:
                missing_envs.append(str(pwd_env))
            env_hint = f"; missing environment variable(s): {', '.join(missing_envs)}" if missing_envs else ""
            raise ConfigError(
                f"Missing email config keys: {', '.join(missing)}{env_hint}. "
                "Please export the required variables (in cron/non-login shells as well), or pass --skip-email."
            )


def ensure_directories(config: dict) -> None:
    paths = config["paths"]
    for key in ["data_dir", "output_dir"]:
        Path(paths[key]).mkdir(parents=True, exist_ok=True)


def ensure_snapshot_columns(conn: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(symbol_snapshot)").fetchall()
    }
    additions = {
        "dividend_yield": "ALTER TABLE symbol_snapshot ADD COLUMN dividend_yield REAL",
        "dividend_ttm": "ALTER TABLE symbol_snapshot ADD COLUMN dividend_ttm REAL",
        "dividend_updated_at": "ALTER TABLE symbol_snapshot ADD COLUMN dividend_updated_at TEXT",
        "consecutive_dividend_years": "ALTER TABLE symbol_snapshot ADD COLUMN consecutive_dividend_years INTEGER",
        "dividend_yield_10y_percentile": "ALTER TABLE symbol_snapshot ADD COLUMN dividend_yield_10y_percentile REAL",
        "dividend_yield_10y_median": "ALTER TABLE symbol_snapshot ADD COLUMN dividend_yield_10y_median REAL",
        "div_pct_start_date": "ALTER TABLE symbol_snapshot ADD COLUMN div_pct_start_date TEXT",
        "div_pct_end_date": "ALTER TABLE symbol_snapshot ADD COLUMN div_pct_end_date TEXT",
        "div_pct_sample_size": "ALTER TABLE symbol_snapshot ADD COLUMN div_pct_sample_size INTEGER",
        "div_pct_span_years": "ALTER TABLE symbol_snapshot ADD COLUMN div_pct_span_years REAL",
    }
    changed = False
    for column_name, sql in additions.items():
        if column_name not in columns:
            conn.execute(sql)
            changed = True
    if changed:
        conn.commit()


def ensure_index_snapshot_columns(conn: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(index_snapshot)").fetchall()
    }
    additions = {
        "close_updated_at": "ALTER TABLE index_snapshot ADD COLUMN close_updated_at TEXT",
        "pe_updated_at": "ALTER TABLE index_snapshot ADD COLUMN pe_updated_at TEXT",
        "div_updated_at": "ALTER TABLE index_snapshot ADD COLUMN div_updated_at TEXT",
    }
    changed = False
    for column_name, sql in additions.items():
        if column_name not in columns:
            conn.execute(sql)
            changed = True
    if changed:
        conn.commit()


def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS symbols (
            symbol_code TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            source_line TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS valuation_daily (
            symbol_code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            pe_ttm REAL,
            pb REAL,
            PRIMARY KEY (symbol_code, trade_date)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS symbol_snapshot (
            symbol_code TEXT PRIMARY KEY,
            industry TEXT,
            current_price REAL,
            price_trade_date TEXT,
            dividend_yield REAL,
            dividend_ttm REAL,
            dividend_updated_at TEXT,
            consecutive_dividend_years INTEGER,
            dividend_yield_10y_percentile REAL,
            dividend_yield_10y_median REAL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS index_snapshot (
            index_code TEXT PRIMARY KEY,
            index_name TEXT NOT NULL,
            close_price REAL,
            pe_ttm REAL,
            pe_10y_percentile REAL,
            dividend_yield REAL,
            temperature REAL,
            eval_text TEXT,
            updated_at TEXT NOT NULL,
            close_updated_at TEXT,
            pe_updated_at TEXT,
            div_updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_basic_cache (
            symbol_code TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    ensure_snapshot_columns(conn)
    ensure_index_snapshot_columns(conn)
    conn.commit()
    return conn


def normalize_symbol_code(raw: str) -> Optional[str]:
    text = str(raw).strip().upper()
    if not text:
        return None
    match = re.search(r"(\d{6})", text)
    if not match:
        return None
    return match.group(1)


def load_stock_pool(pool_path: Path) -> list[tuple[str, Optional[str], str]]:
    rows: list[tuple[str, Optional[str], str]] = []
    with pool_path.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "," in line or "，" in line:
                normalized = line.replace("，", ",")
                explicit_code, display_name = [part.strip() for part in normalized.split(",", 1)]
                rows.append((display_name or explicit_code, normalize_symbol_code(explicit_code), line))
                continue

            parts = line.split(None, 1)
            if len(parts) == 2:
                explicit_code, display_name = parts[0].strip(), parts[1].strip()
                normalized_code = normalize_symbol_code(explicit_code)
                if normalized_code:
                    rows.append((display_name or explicit_code, normalized_code, line))
                    continue

            rows.append((line, None, line))
    if not rows:
        raise ConfigError(f"Stock pool is empty: {pool_path}")
    return rows


def fetch_stock_basic() -> Optional[pd.DataFrame]:
    try:
        frame = ak.stock_info_a_code_name()
    except Exception as exc:
        logger.warning("AkShare stock_info_a_code_name failed (common on overseas cloud IPs): %s", exc)
        return None

    if frame is None or frame.empty:
        return None

    rename_map = {}
    if "code" in frame.columns:
        rename_map["code"] = "symbol_code"
    elif "证券代码" in frame.columns:
        rename_map["证券代码"] = "symbol_code"

    if "name" in frame.columns:
        rename_map["name"] = "display_name"
    elif "证券简称" in frame.columns:
        rename_map["证券简称"] = "display_name"
    elif "名称" in frame.columns:
        rename_map["名称"] = "display_name"

    frame = frame.rename(columns=rename_map)
    if "symbol_code" not in frame.columns or "display_name" not in frame.columns:
        return None

    frame = frame[["symbol_code", "display_name"]].copy()
    frame["symbol_code"] = frame["symbol_code"].map(normalize_symbol_code)
    frame["display_name"] = frame["display_name"].astype(str).str.strip()
    frame = frame.dropna(subset=["symbol_code"])
    frame = frame.drop_duplicates(subset=["symbol_code", "display_name"])
    return frame


def _names_roughly_match(pool_name: str, official_name: str) -> bool:
    norm_pool = unicodedata.normalize("NFKC", pool_name).replace(" ", "").upper()
    norm_official = unicodedata.normalize("NFKC", official_name).replace(" ", "").upper()
    if not norm_pool or not norm_official:
        return True
    if norm_pool == norm_official or norm_pool in norm_official or norm_official in norm_pool:
        return True
    # 至少有 2 个连续相同字符（兼容简称微调如去“股份”/前缀差异）
    for i in range(len(norm_pool) - 1):
        if norm_pool[i : i + 2] in norm_official:
            return True
    return False


def save_stock_basic_cache(
    conn: sqlite3.Connection,
    stock_basic: pd.DataFrame,
    updated_at: Optional[str] = None,
) -> int:
    if stock_basic is None or stock_basic.empty:
        return 0
    if "symbol_code" not in stock_basic.columns or "display_name" not in stock_basic.columns:
        return 0
    ts = updated_at or datetime.now().isoformat(timespec="seconds")
    dedup = stock_basic.dropna(subset=["symbol_code", "display_name"]).drop_duplicates(subset=["symbol_code"])
    payload = [
        (str(row.symbol_code).strip(), str(row.display_name).strip(), ts)
        for row in dedup.itertuples(index=False)
        if str(row.symbol_code).strip() and str(row.display_name).strip()
    ]
    if not payload:
        return 0
    conn.executemany(
        """
        INSERT INTO stock_basic_cache (symbol_code, display_name, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(symbol_code) DO UPDATE SET
            display_name = excluded.display_name,
            updated_at = excluded.updated_at
        """,
        payload,
    )
    conn.commit()
    return len(payload)


def load_stock_basic_cache(
    conn: sqlite3.Connection,
    symbol_codes: Optional[list[str]] = None,
    ref_today: Optional[date] = None,
    max_age_days: int = STOCK_BASIC_CACHE_MAX_AGE_DAYS,
) -> tuple[dict[str, str], Optional[str], Optional[str]]:
    """
    从本地 SQLite 读取基础代码表缓存。
    返回: (valid_name_map, latest_updated_date_yyyy_mm_dd, expired_warning_or_none)
    超过 max_age_days（默认 90 天）的记录视为过期，不返回且给出过期告警。
    """
    if symbol_codes:
        placeholders = ",".join("?" for _ in symbol_codes)
        rows = conn.execute(
            f"SELECT symbol_code, display_name, updated_at FROM stock_basic_cache WHERE symbol_code IN ({placeholders})",
            tuple(symbol_codes),
        ).fetchall()
    else:
        rows = conn.execute("SELECT symbol_code, display_name, updated_at FROM stock_basic_cache").fetchall()

    if not rows:
        return {}, None, None

    today = ref_today or date.today()
    valid_map: dict[str, str] = {}
    valid_dates: list[date] = []
    all_dates: list[date] = []

    for code, name, updated_at in rows:
        parsed = pd.to_datetime(str(updated_at), errors="coerce")
        if pd.isna(parsed):
            continue
        upd_date = parsed.date()
        all_dates.append(upd_date)
        age_days = (today - upd_date).days
        if age_days <= max_age_days:
            valid_map[str(code).strip()] = str(name).strip()
            valid_dates.append(upd_date)

    if valid_map:
        latest_date = max(valid_dates).strftime("%Y-%m-%d")
        return valid_map, latest_date, None

    if all_dates:
        latest_expired = max(all_dates).strftime("%Y-%m-%d")
        warn = f"基础代码表本地缓存已过期（更新于 {latest_expired}，超过 {max_age_days} 天），不再用于名称校验"
        logger.warning(warn)
        return {}, latest_expired, warn

    return {}, None, None


def resolve_name_verification_source(
    conn: sqlite3.Connection,
    pool_rows: list[tuple[str, Optional[str], str]],
    stock_basic: Optional[pd.DataFrame],
    ref_today: Optional[date] = None,
) -> tuple[
    Optional[pd.DataFrame],
    Optional[dict[str, str]],
    Optional[str],
    Optional[str],
    dict[str, str],
    list[str],
]:
    """
    按优先级选择代码-名称一致性校验数据源：
    1. 基础代码表实时数据（stock_info_a_code_name）→ 顺手更新本地 SQLite 缓存
    2. 东财数据中心实时兜底（RPT_F10_BASIC_ORGINFO 一次拉取简称+行业，行业供后续复用）
    3. 基础代码表本地 SQLite 缓存（90 天内有效，超期废弃并告警）
    返回: (stock_basic, fallback_name_map, fallback_source_label, fallback_source_note, prefetched_industries, extra_warnings)
    """
    if stock_basic is not None and not stock_basic.empty:
        try:
            save_stock_basic_cache(conn, stock_basic)
        except Exception as exc:
            logger.warning("Failed to save stock_basic_cache: %s", exc)
        return stock_basic, None, None, None, {}, []

    explicit_codes = list(dict.fromkeys(code for _, code, _ in pool_rows if code))
    if explicit_codes:
        orginfo_map = fetch_eastmoney_orginfo_map(explicit_codes)
        em_name_map = {code: info["display_name"] for code, info in orginfo_map.items() if info.get("display_name")}
        em_industry_map = {code: info["industry"] for code, info in orginfo_map.items() if info.get("industry")}
        if em_name_map:
            logger.info(
                "基础代码表拉取失败，已改用东财数据中心 RPT_F10_BASIC_ORGINFO 兜底进行代码名称一致性校验（命中 %d/%d 只）",
                len(em_name_map),
                len(explicit_codes),
            )
            return None, em_name_map, "东财数据中心", None, em_industry_map, []

        cache_name_map, cache_date, expired_warn = load_stock_basic_cache(
            conn, symbol_codes=explicit_codes, ref_today=ref_today
        )
        if cache_name_map:
            note = f"名称校验使用本地缓存（更新于 {cache_date}）"
            logger.warning("基础代码表与东财兜底均不可用，%s", note)
            return None, cache_name_map, "本地缓存", note, {}, []
        if expired_warn:
            return None, None, None, None, {}, [expired_warn]

    return None, None, None, None, {}, []


def resolve_symbols(
    pool_rows: list[tuple[str, Optional[str], str]],
    stock_basic: Optional[pd.DataFrame],
    fallback_name_map: Optional[dict[str, str]] = None,
    fallback_source_label: Optional[str] = None,
    fallback_source_note: Optional[str] = None,
) -> tuple[list[SymbolRecord], list[str]]:
    resolved: list[SymbolRecord] = []
    warnings: list[str] = []
    seen_codes: dict[str, SymbolRecord] = {}
    official_name_by_code: Optional[dict[str, str]] = None
    source_desc = "基础代码表"

    if stock_basic is not None and not stock_basic.empty:
        dedup_basic = stock_basic.drop_duplicates(subset=["symbol_code"])
        official_name_by_code = {
            str(row.symbol_code).strip(): str(row.display_name).strip()
            for row in dedup_basic.itertuples(index=False)
        }
        source_desc = "基础代码表"
    elif fallback_name_map:
        official_name_by_code = {
            str(code).strip(): str(name).strip()
            for code, name in fallback_name_map.items()
            if str(code).strip() and str(name).strip()
        }
        source_desc = fallback_source_label or "东财数据中心"
        if fallback_source_note:
            logger.warning(fallback_source_note)
            warnings.append(fallback_source_note)

    unverified_explicit_count = 0

    for display_name, explicit_code, source_line in pool_rows:
        if explicit_code:
            if explicit_code in seen_codes:
                seen_codes[explicit_code].is_deduplicated = True
                msg = f"重复代码去重：{source_line}（代码 {explicit_code} 在股票池中重复出现，已合并保留首条）"
                logger.warning(msg)
                warnings.append(msg)
                continue
            if official_name_by_code is None:
                unverified_explicit_count += 1
                official_name = None
            else:
                official_name = official_name_by_code.get(explicit_code)
                if not official_name:
                    msg = f"名称校验缺失：{source_line}（{source_desc}未查到代码 {explicit_code} 的官方简称，已保留标的但未完成名称核对）"
                    logger.warning(msg)
                    warnings.append(msg)
            if (
                official_name
                and display_name
                and display_name != explicit_code
                and not display_name.isdigit()
                and not _names_roughly_match(display_name, official_name)
            ):
                msg = f"跳过异常标的：{source_line}（代码 {explicit_code} 实际对应「{official_name}」，与填写名称「{display_name}」不一致，已跳过）"
                logger.warning(msg)
                warnings.append(msg)
                continue
            record = SymbolRecord(symbol_code=explicit_code, display_name=display_name or official_name or explicit_code)
            seen_codes[explicit_code] = record
            resolved.append(record)
            continue

        if stock_basic is None or stock_basic.empty:
            msg = f"跳过异常标的：{source_line}（基础代码表不可用，无法解析纯名称）"
            logger.warning(msg)
            warnings.append(msg)
            continue

        matches = stock_basic[stock_basic["display_name"] == display_name].copy()
        if matches.empty:
            msg = f"跳过异常标的：{source_line}（未找到精确匹配的股票名称）"
            logger.warning(msg)
            warnings.append(msg)
            continue
        if len(matches) > 1:
            choices = ", ".join(matches["symbol_code"].tolist())
            msg = f"跳过异常标的：{source_line}（存在多个重名匹配：{choices}）"
            logger.warning(msg)
            warnings.append(msg)
            continue

        row = matches.iloc[0]
        matched_code = str(row["symbol_code"])
        if matched_code in seen_codes:
            seen_codes[matched_code].is_deduplicated = True
            msg = f"重复代码去重：{source_line}（代码 {matched_code} 在股票池中重复出现，已合并保留首条）"
            logger.warning(msg)
            warnings.append(msg)
            continue
        record = SymbolRecord(symbol_code=matched_code, display_name=display_name)
        seen_codes[matched_code] = record
        resolved.append(record)

    if official_name_by_code is None and unverified_explicit_count > 0:
        msg = f"本轮未做代码名称一致性校验：基础代码表与兜底源均不可用，{unverified_explicit_count} 只带代码标的已按股票池配置直接解析"
        logger.warning(msg)
        warnings.append(msg)

    return resolved, warnings


def upsert_symbols(conn: sqlite3.Connection, symbols: list[SymbolRecord]) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    payload = [
        (symbol.symbol_code, symbol.display_name, f"{symbol.symbol_code},{symbol.display_name}", now)
        for symbol in symbols
    ]
    conn.executemany(
        """
        INSERT INTO symbols (symbol_code, display_name, source_line, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(symbol_code) DO UPDATE SET
            display_name = excluded.display_name,
            source_line = excluded.source_line,
            updated_at = excluded.updated_at
        """,
        payload,
    )
    conn.commit()


def extract_date_column(frame: pd.DataFrame) -> str:
    for candidate in ["date", "日期", "trade_date"]:
        if candidate in frame.columns:
            return candidate
    raise RuntimeError(f"Unable to find date column in valuation data: {list(frame.columns)}")


def extract_value_column(frame: pd.DataFrame, indicator: str) -> str:
    candidates = ["value", indicator, "市盈率(TTM)", "市净率", "数值"]
    for candidate in candidates:
        if candidate in frame.columns:
            return candidate
    non_date_columns = [column for column in frame.columns if column not in {"date", "日期", "trade_date"}]
    if len(non_date_columns) == 1:
        return non_date_columns[0]
    raise RuntimeError(f"Unable to find value column for {indicator}: {list(frame.columns)}")


def fetch_indicator_history(
    symbol_code: str,
    indicator: str,
    lookback_years: int = 10,
    warnings_out: Optional[list[str]] = None,
    ref_today: Optional[date] = None,
) -> pd.DataFrame:
    frame = None
    used_fallback_all = False
    for period in ("近十年", "全部"):
        try:
            candidate = ak.stock_zh_valuation_baidu(symbol=symbol_code, indicator=indicator, period=period)
        except Exception as exc:
            if period == "全部":
                logger.exception("Failed to fetch valuation history for %s %s: %s", symbol_code, indicator, exc)
            else:
                logger.warning("Failed to fetch %s valuation history for %s %s, falling back to 全部: %s", period, symbol_code, indicator, exc)
            continue
        if candidate is not None and not candidate.empty:
            frame = candidate
            used_fallback_all = (period == "全部")
            break
    if frame is None or frame.empty:
        logger.warning("Empty valuation history for %s %s", symbol_code, indicator)
        if warnings_out is not None:
            warnings_out.append(f"估值历史拉取失败：{symbol_code} {indicator} 近十年与全量接口均无数据（将沿用已有缓存或标为缺失）")
        return pd.DataFrame(columns=["symbol_code", "trade_date", "value"])

    try:
        date_col = extract_date_column(frame)
        value_col = extract_value_column(frame, indicator)
        normalized = frame[[date_col, value_col]].copy()
        normalized.columns = ["trade_date", "value"]
        normalized["trade_date"] = pd.to_datetime(normalized["trade_date"], errors="coerce").dt.strftime("%Y%m%d")
        normalized["value"] = pd.to_numeric(normalized["value"], errors="coerce")
        normalized["symbol_code"] = symbol_code
        normalized = normalized.dropna(subset=["trade_date"])
        normalized = normalized.drop_duplicates(subset=["symbol_code", "trade_date"])

        # 入库前按回看年限截断，避免全量兜底把远超回看窗口的历史旧数据写入缓存库
        today = ref_today or date.today()
        cutoff_date = (today - timedelta(days=lookback_years * 365 + 31)).strftime("%Y%m%d")
        before_count = len(normalized)
        normalized = normalized[normalized["trade_date"] >= cutoff_date].copy()
        trimmed_count = before_count - len(normalized)
        if used_fallback_all:
            trim_note = f"，已截断 {trimmed_count} 条超期旧数据" if trimmed_count > 0 else ""
            msg = f"估值历史兜底：{symbol_code} {indicator} 近十年接口未返回数据，已改拉全量接口（保留近 {lookback_years} 年窗口{trim_note}）"
            logger.info(msg)
            if warnings_out is not None:
                warnings_out.append(msg)
        return normalized[["symbol_code", "trade_date", "value"]]
    except Exception as exc:
        logger.exception("Failed to normalize valuation history for %s %s: %s", symbol_code, indicator, exc)
        return pd.DataFrame(columns=["symbol_code", "trade_date", "value"])


def _symbol_with_market_prefix(symbol_code: str) -> str:
    if symbol_code.startswith("6"):
        return f"sh{symbol_code}"
    if symbol_code.startswith(("0", "3")):
        return f"sz{symbol_code}"
    return f"bj{symbol_code}"


def fetch_sina_quotes_map(symbol_codes: list[str]) -> dict[str, tuple[float, str]]:
    if not symbol_codes:
        return {}
    prefixed = [_symbol_with_market_prefix(code) for code in symbol_codes]
    url = f"https://hq.sinajs.cn/list={','.join(prefixed)}"
    try:
        resp = requests.get(
            url,
            headers={"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"},
            timeout=6,
        )
        resp.raise_for_status()
        text = resp.text
    except Exception as exc:
        logger.warning("Sina batch quotes failed: %s", exc)
        return {}

    result: dict[str, tuple[float, str]] = {}
    date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    for match in re.finditer(r'hq_str_(?:sh|sz|bj)(\d{6})="([^"]+)"', text):
        code, payload = match.group(1), match.group(2)
        fields = payload.split(",")
        if len(fields) < 31 or not fields[0].strip():
            continue
        prev_close = safe_float(fields[2])
        live_price = safe_float(fields[3])
        price = live_price if (live_price is not None and live_price > 0) else prev_close
        if price is None or price <= 0:
            continue
        if prev_close is not None and prev_close > 0:
            ratio = price / prev_close
            if ratio < 0.45 or ratio > 2.2:
                logger.warning(
                    "Abnormal Sina quote jump for %s (prev=%.2f, last=%.2f), skipped",
                    code,
                    prev_close,
                    price,
                )
                continue

        raw_date = fields[30].strip() if len(fields) > 30 and date_pattern.match(fields[30].strip()) else None
        if raw_date is None:
            for item in reversed(fields):
                candidate = item.strip()
                if date_pattern.match(candidate):
                    raw_date = candidate
                    break
        if raw_date is None:
            continue
        parsed_dt = pd.to_datetime(raw_date, errors="coerce")
        if pd.isna(parsed_dt):
            continue
        if (date.today() - parsed_dt.date()).days > 15:
            logger.warning("Stale Sina quote date for %s: %s, skipped", code, raw_date)
            continue
        result[code] = (float(price), parsed_dt.strftime("%Y%m%d"))
    return result


def is_price_within_reference(
    price: float,
    ref_price: Optional[float],
    max_deviation: float = MAX_PRICE_REFERENCE_DEVIATION,
) -> bool:
    if price <= 0:
        return False
    if ref_price is None or ref_price <= 0:
        return True
    return abs(price - ref_price) / ref_price <= max_deviation


def fetch_recent_reference_close(
    symbol_code: str,
    warnings_out: Optional[list[str]] = None,
) -> tuple[Optional[float], Optional[str], Optional[str]]:
    start_date = (date.today() - timedelta(days=20)).strftime("%Y%m%d")
    end_date = date.today().strftime("%Y%m%d")

    # 1. 腾讯日线接口
    try:
        tx_df = ak.stock_zh_a_hist_tx(
            symbol=_symbol_with_market_prefix(symbol_code),
            start_date=start_date,
            end_date=end_date,
            adjust="",
        )
    except Exception as exc:
        logger.warning("stock_zh_a_hist_tx failed for %s: %s", symbol_code, exc)
        tx_df = None

    if tx_df is not None and not tx_df.empty and {"date", "close"}.issubset(tx_df.columns):
        working = tx_df[["date", "close"]].copy()
        working["date"] = pd.to_datetime(working["date"], errors="coerce")
        working["close"] = pd.to_numeric(working["close"], errors="coerce")
        working = working.dropna(subset=["date", "close"])
        working = working[working["close"] > 0].sort_values("date").reset_index(drop=True)
        if not working.empty:
            price = safe_float(working.iloc[-1]["close"])
            trade_date = working.iloc[-1]["date"].strftime("%Y%m%d")
            sane = True
            if len(working) >= 2:
                prev_price = safe_float(working.iloc[-2]["close"])
                if prev_price and prev_price > 0 and price:
                    if not is_price_within_reference(price, prev_price, MAX_PRICE_REFERENCE_DEVIATION):
                        logger.warning(
                            "Abnormal Tencent daily price jump for %s (prev=%.2f, last=%.2f, date=%s), discarding",
                            symbol_code,
                            prev_price,
                            price,
                            trade_date,
                        )
                        if warnings_out is not None:
                            warnings_out.append(
                                f"现价偏差丢弃：{symbol_code} 腾讯日线最新收盘价 {price:.2f} 较前日 {prev_price:.2f} 偏差超 {MAX_PRICE_REFERENCE_DEVIATION:.0%}，已丢弃"
                            )
                        sane = False
            if sane and price is not None and price > 0 and trade_date:
                return float(price), trade_date, "tencent"

    # 2. 东财日线接口兜底
    try:
        hist = ak.stock_zh_a_hist(symbol=symbol_code, period="daily", start_date=start_date, end_date=end_date, adjust="")
    except Exception as exc:
        logger.warning("stock_zh_a_hist failed for %s: %s", symbol_code, exc)
        hist = None

    if hist is not None and not hist.empty and {"日期", "收盘"}.issubset(hist.columns):
        working = hist[["日期", "收盘"]].copy()
        working["日期"] = pd.to_datetime(working["日期"], errors="coerce")
        working["收盘"] = pd.to_numeric(working["收盘"], errors="coerce")
        working = working.dropna(subset=["日期", "收盘"])
        working = working[working["收盘"] > 0].sort_values("日期").reset_index(drop=True)
        if not working.empty:
            price = safe_float(working.iloc[-1]["收盘"])
            trade_date = working.iloc[-1]["日期"].strftime("%Y%m%d")
            sane = True
            if len(working) >= 2:
                prev_price = safe_float(working.iloc[-2]["收盘"])
                if prev_price and prev_price > 0 and price:
                    if not is_price_within_reference(price, prev_price, MAX_PRICE_REFERENCE_DEVIATION):
                        logger.warning(
                            "Abnormal Eastmoney daily price jump for %s (prev=%.2f, last=%.2f, date=%s), discarding",
                            symbol_code,
                            prev_price,
                            price,
                            trade_date,
                        )
                        if warnings_out is not None:
                            warnings_out.append(
                                f"现价偏差丢弃：{symbol_code} 东财日线最新收盘价 {price:.2f} 较前日 {prev_price:.2f} 偏差超 {MAX_PRICE_REFERENCE_DEVIATION:.0%}，已丢弃"
                            )
                        sane = False
            if sane and price is not None and price > 0 and trade_date:
                return float(price), trade_date, "eastmoney"

    return None, None, None


def fetch_current_price(
    symbol_code: str,
    batch_quotes: Optional[dict[str, tuple[float, str]]] = None,
    fallback_ref_price: Optional[float] = None,
    warnings_out: Optional[list[str]] = None,
) -> tuple[Optional[float], Optional[str], str]:
    hist_price, hist_date, hist_source = fetch_recent_reference_close(symbol_code, warnings_out=warnings_out)
    ref_price = hist_price if hist_price is not None else fallback_ref_price

    # 1. 首选新浪批量实时行情（严格校验非空日期 + 与历史参考收盘价偏差 <= MAX_PRICE_REFERENCE_DEVIATION）
    if batch_quotes and symbol_code in batch_quotes:
        sina_price, sina_date = batch_quotes[symbol_code]
        if not sina_date:
            logger.warning("Sina quote missing trade date for %s, discarded", symbol_code)
            if warnings_out is not None:
                warnings_out.append(f"现价日期缺失：{symbol_code} 新浪行情缺少交易日期，已丢弃并回退")
        elif not is_price_within_reference(float(sina_price), ref_price, MAX_PRICE_REFERENCE_DEVIATION):
            logger.warning(
                "Cross-source price deviation > %.0f%% for %s: sina=%.2f vs ref=%.2f, discarding sina quote",
                MAX_PRICE_REFERENCE_DEVIATION * 100,
                symbol_code,
                sina_price,
                ref_price or 0.0,
            )
            if warnings_out is not None:
                warnings_out.append(
                    f"现价偏差丢弃：{symbol_code} 新浪现价 {sina_price:.2f} 与参考价 {ref_price:.2f} 偏差超 {MAX_PRICE_REFERENCE_DEVIATION:.0%}，已丢弃并回退"
                )
        else:
            logger.info(
                "Price for %s: %.2f (date=%s, source=sina, ref=%s)",
                symbol_code,
                sina_price,
                sina_date,
                f"{ref_price:.2f}" if ref_price is not None else "none",
            )
            return float(sina_price), sina_date, "sina"

    # 2. 次选日线收盘价（腾讯 / 东财）
    if hist_price is not None and hist_date:
        if not is_price_within_reference(hist_price, fallback_ref_price, MAX_PRICE_REFERENCE_DEVIATION):
            logger.warning(
                "Cross-source price deviation > %.0f%% for %s: %s=%.2f vs cache_ref=%.2f, discarded",
                MAX_PRICE_REFERENCE_DEVIATION * 100,
                symbol_code,
                hist_source,
                hist_price,
                fallback_ref_price or 0.0,
            )
            if warnings_out is not None:
                warnings_out.append(
                    f"现价偏差丢弃：{symbol_code} {hist_source} 收盘价 {hist_price:.2f} 与缓存参考价 {fallback_ref_price:.2f} 偏差超 {MAX_PRICE_REFERENCE_DEVIATION:.0%}，已丢弃"
                )
        else:
            logger.info("Price for %s: %.2f (date=%s, source=%s)", symbol_code, hist_price, hist_date, hist_source)
            return float(hist_price), hist_date, str(hist_source or "hist")

    logger.warning("All live price sources failed or rejected for %s", symbol_code)
    return None, None, "none"


def fetch_eastmoney_orginfo_map(symbol_codes: list[str]) -> dict[str, dict[str, str]]:
    """
    通过东财数据中心 RPT_F10_BASIC_ORGINFO 一次批量获取股票简称与所属行业（海外云 IP 亦可用）。
    返回: {symbol_code: {"display_name": ..., "industry": ...}}
    """
    if not symbol_codes:
        return {}
    result: dict[str, dict[str, str]] = {}
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
    chunk_size = 50
    for start in range(0, len(symbol_codes), chunk_size):
        chunk = symbol_codes[start : start + chunk_size]
        in_clause = ",".join(f'"{code}"' for code in chunk)
        params = {
            "reportName": "RPT_F10_BASIC_ORGINFO",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,EM2016,INDUSTRYCSRC1",
            "filter": f"(SECURITY_CODE in ({in_clause}))",
            "pageSize": str(chunk_size),
            "pageNumber": "1",
            "source": "WEB",
            "client": "WEB",
        }
        try:
            resp = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            resp.raise_for_status()
            items = (resp.json().get("result") or {}).get("data") or []
            for item in items:
                code = normalize_symbol_code(item.get("SECURITY_CODE", ""))
                if not code:
                    continue
                name = str(item.get("SECURITY_NAME_ABBR") or "").strip()
                ind = str(item.get("EM2016") or item.get("INDUSTRYCSRC1") or "").strip()
                if name or ind:
                    result[code] = {"display_name": name, "industry": ind}
        except Exception as exc:
            logger.warning("Eastmoney datacenter batch orginfo fetch failed for %d symbols: %s", len(chunk), exc)
    return result


def fetch_eastmoney_industry_map(symbol_codes: list[str]) -> dict[str, str]:
    """
    通过东财数据中心 RPT_F10_BASIC_ORGINFO 批量获取股票所属行业（较 push2 更稳定，海外云 IP 亦可用）。
    """
    orginfo = fetch_eastmoney_orginfo_map(symbol_codes)
    return {code: info["industry"] for code, info in orginfo.items() if info.get("industry")}


def fetch_industry(symbol_code: str) -> Optional[str]:
    # 1. 首选东财数据中心 RPT_F10_BASIC_ORGINFO
    batch = fetch_eastmoney_industry_map([symbol_code])
    if symbol_code in batch:
        return batch[symbol_code]

    # 2. 兜底 AkShare stock_individual_info_em（push2 节点在某些网络下易断开）
    try:
        frame = ak.stock_individual_info_em(symbol=symbol_code)
    except Exception as exc:
        logger.warning("stock_individual_info_em failed for %s: %s", symbol_code, exc)
        return None
    if frame is None or frame.empty or not {"item", "value"}.issubset(frame.columns):
        logger.warning("stock_individual_info_em returned empty/unexpected columns for %s", symbol_code)
        return None

    info_map = dict(zip(frame["item"].astype(str), frame["value"]))
    for key in ["行业", "所属行业"]:
        industry = str(info_map.get(key, "")).strip()
        if industry:
            return industry
    logger.warning("Industry field empty in stock_individual_info_em for %s", symbol_code)
    return None


def suggest_primary_indicator(display_name: str, industry: Optional[str]) -> str:
    text = f"{display_name} {industry or ''}"

    # 优先匹配明确适合 PE 为主的稳定现金流/消费/公用事业/高速标的，避免被宽泛行业名（如“铁路公路”）误伤
    pe_priority_keywords = [
        "高速",
        "公路",
        "移动",
        "通信",
        "电信",
        "公用事业",
        "电力",
        "水电",
        "核电",
        "长江电力",
        "川投能源",
        "家电",
        "美的",
        "格力",
        "电器",
        "伊利",
        "双汇",
        "食品",
        "乳业",
        "饮料",
        "出版",
        "传媒",
    ]
    if any(keyword in display_name for keyword in pe_priority_keywords) or any(
        keyword in (industry or "")
        for keyword in ["通信", "电信", "公用事业", "电力", "高速公路", "家电", "白色家电", "食品", "乳品", "饮料", "出版", "传媒"]
    ):
        return "PE为主，股息率补充，PB辅助"

    dividend_pb_keywords = [
        "银行",
        "保险",
        "煤",
        "煤炭",
        "石油",
        "海油",
        "石化",
        "矿",
        "矿业",
        "有色",
        "铝",
        "铜",
        "黄金",
        "航运",
        "海运",
        "港口",
        "上港",
        "海控",
        "建筑",
        "交建",
        "工程",
        "铁路",
        "基建",
        "神华",
        "人寿",
        "太保",
    ]
    if any(keyword in text for keyword in dividend_pb_keywords):
        if "保险" in text or "人寿" in text or "太保" in text:
            return "PB为主，股息率补充，EV辅助"
        return "PB为主，股息率补充，PE辅助"

    return "PB为主，股息率补充，PE辅助"


def primary_indicator_percentile(primary_indicator: str, pe_percentile: Optional[float], pb_percentile: Optional[float]) -> Optional[float]:
    if str(primary_indicator).startswith("PB"):
        return pb_percentile
    return pe_percentile


def load_symbol_snapshot(
    conn: sqlite3.Connection,
    symbol_code: str,
) -> tuple[
    Optional[str],
    Optional[float],
    Optional[str],
    Optional[float],
    Optional[float],
    Optional[str],
    Optional[int],
    Optional[float],
    Optional[float],
    Optional[str],
    Optional[str],
    Optional[int],
    Optional[float],
]:
    row = conn.execute(
        """
        SELECT industry, current_price, price_trade_date, dividend_yield, dividend_ttm, dividend_updated_at,
               consecutive_dividend_years, dividend_yield_10y_percentile, dividend_yield_10y_median,
               div_pct_start_date, div_pct_end_date, div_pct_sample_size, div_pct_span_years
        FROM symbol_snapshot
        WHERE symbol_code = ?
        """,
        (symbol_code,),
    ).fetchone()
    if row is None:
        return None, None, None, None, None, None, None, None, None, None, None, None, None
    (
        industry,
        current_price,
        price_trade_date,
        dividend_yield,
        dividend_ttm,
        dividend_updated_at,
        consecutive_years,
        div_pct,
        div_median,
        div_pct_start,
        div_pct_end,
        div_pct_size,
        div_pct_span,
    ) = row
    return (
        industry,
        safe_float(current_price),
        price_trade_date,
        safe_float(dividend_yield),
        safe_float(dividend_ttm),
        dividend_updated_at,
        int(consecutive_years) if consecutive_years is not None else None,
        safe_float(div_pct),
        safe_float(div_median),
        div_pct_start,
        div_pct_end,
        int(div_pct_size) if div_pct_size is not None else None,
        safe_float(div_pct_span),
    )


def upsert_symbol_snapshot(
    conn: sqlite3.Connection,
    symbol_code: str,
    industry: Optional[str],
    current_price: Optional[float],
    price_trade_date: Optional[str],
    dividend_yield: Optional[float],
    dividend_ttm: Optional[float],
    dividend_updated_at: Optional[str],
    consecutive_dividend_years: Optional[int],
    dividend_yield_10y_percentile: Optional[float] = None,
    dividend_yield_10y_median: Optional[float] = None,
    div_pct_start_date: Optional[str] = None,
    div_pct_end_date: Optional[str] = None,
    div_pct_sample_size: Optional[int] = None,
    div_pct_span_years: Optional[float] = None,
) -> None:
    (
        existing_industry,
        existing_price,
        existing_price_trade_date,
        existing_dividend_yield,
        existing_dividend_ttm,
        existing_dividend_updated_at,
        existing_consecutive_years,
        existing_div_pct,
        existing_div_median,
        existing_div_pct_start,
        existing_div_pct_end,
        existing_div_pct_size,
        existing_div_pct_span,
    ) = load_symbol_snapshot(conn, symbol_code)
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO symbol_snapshot (
            symbol_code, industry, current_price, price_trade_date,
            dividend_yield, dividend_ttm, dividend_updated_at, consecutive_dividend_years,
            dividend_yield_10y_percentile, dividend_yield_10y_median,
            div_pct_start_date, div_pct_end_date, div_pct_sample_size, div_pct_span_years,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol_code) DO UPDATE SET
            industry = excluded.industry,
            current_price = excluded.current_price,
            price_trade_date = excluded.price_trade_date,
            dividend_yield = excluded.dividend_yield,
            dividend_ttm = excluded.dividend_ttm,
            dividend_updated_at = excluded.dividend_updated_at,
            consecutive_dividend_years = excluded.consecutive_dividend_years,
            dividend_yield_10y_percentile = excluded.dividend_yield_10y_percentile,
            dividend_yield_10y_median = excluded.dividend_yield_10y_median,
            div_pct_start_date = excluded.div_pct_start_date,
            div_pct_end_date = excluded.div_pct_end_date,
            div_pct_sample_size = excluded.div_pct_sample_size,
            div_pct_span_years = excluded.div_pct_span_years,
            updated_at = excluded.updated_at
        """,
        (
            symbol_code,
            industry if industry else existing_industry,
            current_price if current_price is not None else existing_price,
            price_trade_date if price_trade_date else existing_price_trade_date,
            dividend_yield if dividend_yield is not None else existing_dividend_yield,
            dividend_ttm if dividend_ttm is not None else existing_dividend_ttm,
            dividend_updated_at if dividend_updated_at else existing_dividend_updated_at,
            consecutive_dividend_years if consecutive_dividend_years is not None else existing_consecutive_years,
            dividend_yield_10y_percentile if dividend_yield_10y_percentile is not None else existing_div_pct,
            dividend_yield_10y_median if dividend_yield_10y_median is not None else existing_div_median,
            div_pct_start_date if div_pct_start_date else existing_div_pct_start,
            div_pct_end_date if div_pct_end_date else existing_div_pct_end,
            div_pct_sample_size if div_pct_sample_size is not None else existing_div_pct_size,
            div_pct_span_years if div_pct_span_years is not None else existing_div_pct_span,
            now,
        ),
    )
    conn.commit()


def sync_symbol_history(
    conn: sqlite3.Connection,
    symbol_code: str,
    lookback_years: int = 10,
    warnings_out: Optional[list[str]] = None,
) -> int:
    pe_frame = fetch_indicator_history(
        symbol_code, "市盈率(TTM)", lookback_years=lookback_years, warnings_out=warnings_out
    ).rename(columns={"value": "pe_ttm"})
    pb_frame = fetch_indicator_history(
        symbol_code, "市净率", lookback_years=lookback_years, warnings_out=warnings_out
    ).rename(columns={"value": "pb"})

    merged = pd.merge(pe_frame, pb_frame, on=["symbol_code", "trade_date"], how="outer")
    if merged.empty:
        return 0

    merged = merged.sort_values("trade_date").reset_index(drop=True)
    conn.executemany(
        """
        INSERT INTO valuation_daily (symbol_code, trade_date, pe_ttm, pb)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(symbol_code, trade_date) DO UPDATE SET
            pe_ttm = COALESCE(excluded.pe_ttm, valuation_daily.pe_ttm),
            pb = COALESCE(excluded.pb, valuation_daily.pb)
        """,
        merged[["symbol_code", "trade_date", "pe_ttm", "pb"]].itertuples(index=False, name=None),
    )
    conn.commit()
    return len(merged)


def load_symbol_history(conn: sqlite3.Connection, symbol_code: str, start_date: str) -> pd.DataFrame:
    return pd.read_sql_query(
        """
        SELECT symbol_code, trade_date, pe_ttm, pb
        FROM valuation_daily
        WHERE symbol_code = ? AND trade_date >= ?
        ORDER BY trade_date ASC
        """,
        conn,
        params=(symbol_code, start_date),
    )


def percentile_of_current(series: pd.Series) -> Optional[float]:
    numeric = pd.to_numeric(series, errors="coerce").dropna()
    if numeric.empty:
        return None
    current = float(numeric.iloc[-1])
    if current <= 0:
        return None
    valid = numeric[numeric > 0]
    if valid.empty:
        return None
    return float((valid <= current).mean())


def days_since_yyyymmdd(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    parsed = pd.to_datetime(str(text), errors="coerce")
    if pd.isna(parsed):
        return None
    return (date.today() - parsed.date()).days


def safe_float(value) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(numeric):
        return None
    return numeric


def normalize_cn_columns(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.copy()


def first_matching_column(columns: list[str], keywords: list[str]) -> Optional[str]:
    for column in columns:
        text = str(column)
        if all(keyword in text for keyword in keywords):
            return column
    return None


def _records_df_to_tuples(div_records: pd.DataFrame) -> list[tuple[pd.Timestamp, Optional[str], str, float, str]]:
    result: list[tuple[pd.Timestamp, Optional[str], str, float, str]] = []
    for idx, r in enumerate(div_records.itertuples(index=False)):
        raw_key = getattr(r, "report_period_key", None)
        report_key = None if raw_key is None or pd.isna(raw_key) else str(raw_key).strip()
        if not report_key:
            report_key = None
        raw_type = getattr(r, "plan_type", "regular")
        plan_type = "regular" if raw_type is None or pd.isna(raw_type) else str(raw_type).strip() or "regular"
        raw_uid = getattr(r, "record_uid", str(idx))
        uid = str(idx) if raw_uid is None or pd.isna(raw_uid) else str(raw_uid)
        result.append((pd.Timestamp(r.event_date), report_key, plan_type, float(r.dps), uid))
    return result


def fetch_clean_dividend_records(symbol_code: str) -> pd.DataFrame:
    """
    优先从东财分红配送明细(stock_fhps_detail_em)获取已实施分红及报告期，
    失败或为空时回退至 stock_history_dividend_detail。
    返回列: ["report_date", "event_date", "dps", "report_period_key", "plan_type", "record_uid"]，按 event_date 升序排列。
    """
    empty_df = pd.DataFrame(columns=["report_date", "event_date", "dps", "report_period_key", "plan_type", "record_uid"])

    try:
        frame = ak.stock_fhps_detail_em(symbol=symbol_code)
        if frame is not None and not frame.empty and "现金分红-现金分红比例" in frame.columns:
            working = frame.copy()
            if "方案进度" in working.columns:
                working = working[working["方案进度"].astype(str).str.contains("实施", na=False)].copy()
            if not working.empty:
                dps = pd.to_numeric(working["现金分红-现金分红比例"], errors="coerce") / 10.0
                report_date = (
                    pd.to_datetime(working["报告期"], errors="coerce")
                    if "报告期" in working.columns
                    else pd.Series(pd.NaT, index=working.index)
                )
                latest_ann = (
                    pd.to_datetime(working["最新公告日期"], errors="coerce")
                    if "最新公告日期" in working.columns
                    else pd.Series(pd.NaT, index=working.index)
                )
                ex_date = (
                    pd.to_datetime(working["除权除息日"], errors="coerce")
                    if "除权除息日" in working.columns
                    else pd.Series(pd.NaT, index=working.index)
                )
                event_date = ex_date.fillna(latest_ann)
                # 使用完整报告期日期 YYYY-MM-DD（区别不同年份与不同期次）
                report_period_key = report_date.dt.strftime("%Y-%m-%d").where(report_date.notna(), None)
                if "现金分红-现金分红比例描述" in working.columns:
                    desc_series = working["现金分红-现金分红比例描述"].astype(str)
                    plan_type = desc_series.map(lambda s: "special" if "特别" in s else "regular")
                else:
                    plan_type = pd.Series(["regular"] * len(working), index=working.index)
                record_uid = pd.Series([f"em_{i}" for i in range(len(working))], index=working.index)

                cleaned = pd.DataFrame(
                    {
                        "report_date": report_date,
                        "event_date": event_date,
                        "dps": dps,
                        "report_period_key": report_period_key,
                        "plan_type": plan_type,
                        "record_uid": record_uid,
                    }
                )
                cleaned = cleaned.dropna(subset=["event_date", "dps"])
                cleaned = cleaned[cleaned["dps"] > 0]
                if not cleaned.empty:
                    return cleaned.sort_values("event_date").reset_index(drop=True)
    except Exception as exc:
        logger.warning("stock_fhps_detail_em failed for %s, falling back to stock_history_dividend_detail: %s", symbol_code, exc)

    try:
        frame = ak.stock_history_dividend_detail(symbol=symbol_code, indicator="分红")
    except Exception:
        return empty_df
    if frame is None or frame.empty:
        return empty_df

    frame = normalize_cn_columns(frame)
    columns = list(frame.columns)
    announcement_col = first_matching_column(columns, ["公告"])
    dividend_col = first_matching_column(columns, ["派息"])
    status_col = first_matching_column(columns, ["进度"])

    if announcement_col is None and len(columns) >= 1:
        announcement_col = columns[0]
    if dividend_col is None and len(columns) >= 4:
        dividend_col = columns[3]
    if status_col is None and len(columns) >= 5:
        status_col = columns[4]
    if announcement_col is None or dividend_col is None:
        return empty_df

    working = frame.copy()
    if status_col is not None:
        working = working[working[status_col].astype(str).str.contains("实施", na=False)].copy()
    if working.empty:
        return empty_df

    event_date = pd.to_datetime(working[announcement_col], errors="coerce")
    dps = pd.to_numeric(working[dividend_col], errors="coerce") / 10.0
    cleaned = pd.DataFrame(
        {
            "report_date": pd.Series(pd.NaT, index=working.index),
            "event_date": event_date,
            "dps": dps,
            "report_period_key": [None] * len(working),
            "plan_type": ["regular"] * len(working),
            "record_uid": [f"fb_{i}" for i in range(len(working))],
        }
    )
    cleaned = cleaned.dropna(subset=["event_date", "dps"])
    cleaned = cleaned[cleaned["dps"] > 0]
    if cleaned.empty:
        return empty_df
    return cleaned.sort_values("event_date").reset_index(drop=True)


def compute_ttm_dps_from_records(
    records: list[tuple],
    ref_date: pd.Timestamp,
    window_days: int = 410,
    warnings_out: Optional[list[str]] = None,
    symbol_label: str = "",
) -> Optional[float]:
    """
    基于按 event_date 升序排列的分红记录计算近 window_days（默认 410 天）已实施每股分红：
    - 严格窗口：无记录时直接返回 None（无 550 天超期兜底）；
    - 同事件去重：按 (完整报告期 YYYY-MM-DD, plan_type) 去重修订记录，不误合并同日同额不同事件；
    - 跨年同季度常规分红去重：regular 类型按 (MM-DD, "regular") 保留窗口内最新年份一期；special 特别分红独立保留；
    - 缺报告期记录：按 record_uid 区分同日同额事件；若同日同额且缺少可区分标识（uid 为空或重复），保留两笔不静默误合并并记录警告；
      仅当与任意已保留 regular 记录间隔 320~410 天时视作跨年同批次重复并跳过。
    兼容 3 元组 (event_date, report_date_str, dps) 与 5 元组 (event_date, report_date_str, plan_type, dps, record_uid)。
    """
    normalized: list[tuple[pd.Timestamp, Optional[str], str, float, str]] = []
    for idx, rec in enumerate(records):
        if len(rec) == 3:
            ev_dt, rep_key, dps_val = rec
            normalized.append((pd.Timestamp(ev_dt), rep_key, "regular", float(dps_val), ""))
        else:
            ev_dt, rep_key, p_type, dps_val, uid = rec
            uid_str = "" if uid is None or (isinstance(uid, float) and math.isnan(uid)) else str(uid).strip()
            normalized.append((pd.Timestamp(ev_dt), rep_key, str(p_type or "regular"), float(dps_val), uid_str))

    cutoff = ref_date - pd.Timedelta(days=window_days)
    window = [r for r in normalized if cutoff <= r[0] <= ref_date]
    if not window:
        return None

    seen_event_keys: set[tuple[str, str]] = set()
    seen_regular_cycles: set[tuple[str, str]] = set()
    seen_fallback_by_day_amt: dict[tuple[str, str, float], list[str]] = {}
    kept_regular_dates: list[pd.Timestamp] = []
    total_dps = 0.0

    for ev_date, report_key, plan_type, dps, uid in reversed(window):
        if dps <= 0:
            continue
        if report_key is not None:
            event_key = (report_key, plan_type)
            if event_key in seen_event_keys:
                continue
            if plan_type == "regular" and len(report_key) >= 10:
                cycle_key = (report_key[5:10], "regular")
                if cycle_key in seen_regular_cycles:
                    continue
                seen_regular_cycles.add(cycle_key)
                kept_regular_dates.append(ev_date)
            seen_event_keys.add(event_key)
            total_dps += dps
        else:
            if plan_type == "regular" and any(320 <= (kept_dt - ev_date).days <= window_days for kept_dt in kept_regular_dates):
                continue
            day_amt_key = (ev_date.strftime("%Y-%m-%d"), plan_type, round(dps, 6))
            prev_uids = seen_fallback_by_day_amt.get(day_amt_key, [])
            if prev_uids and ((not uid) or (uid in prev_uids)):
                prefix = f"{symbol_label} " if symbol_label else ""
                msg = (
                    f"分红去重提醒：{prefix}{day_amt_key[0]} 存在多笔同日同额({dps:.4f}元)且缺报告期/唯一标识的分红记录，"
                    "为避免误合并已全部保留，请人工核对"
                )
                logger.warning(msg)
                if warnings_out is not None and msg not in warnings_out:
                    warnings_out.append(msg)
            seen_fallback_by_day_amt.setdefault(day_amt_key, []).append(uid)
            if plan_type == "regular":
                kept_regular_dates.append(ev_date)
            total_dps += dps

    return float(total_dps) if total_dps > 0 else None


def fetch_dividend_metrics(
    symbol_code: str,
    current_price: Optional[float],
    div_records: Optional[pd.DataFrame] = None,
    warnings_out: Optional[list[str]] = None,
) -> tuple[Optional[float], Optional[float], Optional[str], Optional[int]]:
    if div_records is None:
        div_records = fetch_clean_dividend_records(symbol_code)
    if div_records is None or div_records.empty:
        return None, None, None, None

    latest_date = pd.Timestamp(div_records["event_date"].iloc[-1]).strftime("%Y%m%d")

    # 计算连续分红年数（优先使用报告期年份，回退除权/公告年份）
    valid_report_years = div_records["report_date"].dropna().dt.year
    if not valid_report_years.empty:
        dividend_years = set(valid_report_years.astype(int).tolist())
    else:
        dividend_years = set(div_records["event_date"].dropna().dt.year.astype(int).tolist())

    consecutive_years = 0
    if dividend_years and max(dividend_years) >= date.today().year - 2:
        check_year = max(dividend_years)
        while check_year in dividend_years:
            consecutive_years += 1
            check_year -= 1

    records = _records_df_to_tuples(div_records)
    dividend_ttm = compute_ttm_dps_from_records(
        records, pd.Timestamp(date.today()), warnings_out=warnings_out, symbol_label=symbol_code
    )
    if dividend_ttm is None or dividend_ttm <= 0 or current_price is None or current_price <= 0:
        return None, dividend_ttm, latest_date, consecutive_years

    dividend_yield = dividend_ttm / current_price
    return dividend_yield, dividend_ttm, latest_date, consecutive_years


def dividend_passes_threshold(dividend_yield: Optional[float], dividend_threshold: float) -> Optional[bool]:
    if dividend_yield is None:
        return None
    return dividend_yield >= dividend_threshold


def calculate_dividend_yield_stats(
    price_df: pd.DataFrame,
    records: list[tuple],
    current_yield: float,
    ref_today: Optional[date] = None,
) -> tuple[Optional[float], Optional[float], Optional[str], Optional[str], int, float]:
    """
    基于历史收盘价与分红记录计算股息率历史分位及实际样本范围。
    返回: (percentile, median_yield, start_yyyymmdd, end_yyyymmdd, sample_size, span_years)
    """
    if price_df is None or price_df.empty or not records or current_yield <= 0:
        return None, None, None, None, 0, 0.0

    today = ref_today or date.today()
    working = price_df.copy()
    working["TRADE_DATE"] = pd.to_datetime(working["TRADE_DATE"], errors="coerce")
    working["CLOSE_PRICE"] = pd.to_numeric(working["CLOSE_PRICE"], errors="coerce")
    working = working.dropna(subset=["TRADE_DATE", "CLOSE_PRICE"]).sort_values("TRADE_DATE").reset_index(drop=True)

    valid_dates: list[pd.Timestamp] = []
    daily_yields: list[float] = []
    for t_date, price in zip(working["TRADE_DATE"], working["CLOSE_PRICE"]):
        if price and price > 0:
            ts = pd.Timestamp(t_date)
            dps = compute_ttm_dps_from_records(records, ts)
            if dps is not None and dps > 0:
                valid_dates.append(ts)
                daily_yields.append(dps / float(price))

    if not daily_yields:
        return None, None, None, None, 0, 0.0

    start_str = valid_dates[0].strftime("%Y%m%d")
    end_str = valid_dates[-1].strftime("%Y%m%d")
    sample_cnt = len(daily_yields)
    span_years = round(max(0.0, (valid_dates[-1] - valid_dates[0]).days / 365.25), 1)
    latest_age = (today - valid_dates[-1].date()).days

    if latest_age > 30 or sample_cnt < 200 or span_years < 3.0:
        logger.warning(
            "Dividend yield history insufficient or stale (range=%s~%s, count=%d, span=%.1fy, age=%dd)",
            start_str,
            end_str,
            sample_cnt,
            span_years,
            latest_age,
        )
        return None, None, start_str, end_str, sample_cnt, span_years

    series = pd.Series(daily_yields)
    pct = float((series <= current_yield).mean())
    median_val = float(series.median())
    return pct, median_val, start_str, end_str, sample_cnt, span_years


def fetch_dividend_yield_percentile(
    symbol_code: str,
    current_price: Optional[float],
    dividend_ttm: Optional[float],
    div_records: Optional[pd.DataFrame] = None,
) -> tuple[Optional[float], Optional[float], Optional[str], Optional[str], int, float]:
    """
    通过东财估值走势（含近 10 年日期过滤与降序取数）与历史分红记录计算股息率历史分位数、中位数及实际样本窗口。
    """
    if not current_price or current_price <= 0 or not dividend_ttm or dividend_ttm <= 0:
        return None, None, None, None, 0, 0.0

    try:
        if div_records is None:
            div_records = fetch_clean_dividend_records(symbol_code)
        if div_records is None or div_records.empty:
            return None, None, None, None, 0, 0.0

        records = _records_df_to_tuples(div_records)
        cutoff_start = (date.today() - timedelta(days=3650 + 10)).strftime("%Y-%m-%d")

        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params = {
            "sortColumns": "TRADE_DATE",
            "sortTypes": "-1",
            "pageSize": "2500",
            "pageNumber": "1",
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": "TRADE_DATE,CLOSE_PRICE",
            "source": "WEB",
            "client": "WEB",
            "filter": f'(SECURITY_CODE="{symbol_code}")(TRADE_DATE>=\'{cutoff_start}\')',
        }
        resp = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        data_json = resp.json()
        items = (data_json.get("result") or {}).get("data") or []
        if not items:
            return None, None, None, None, 0, 0.0

        price_df = pd.DataFrame(items)
        curr_yield = dividend_ttm / current_price
        return calculate_dividend_yield_stats(price_df, records, curr_yield)
    except Exception as exc:
        logger.warning("Failed to calculate dividend yield percentile for %s: %s", symbol_code, exc)
        return None, None, None, None, 0, 0.0


def _resolve_ak_csindex_func(new_name: str, old_name: str):
    """
    AkShare 1.20.44 起将中证指数接口从 stock_zh_index_*_csindex 更名为 index_*_csindex。
    优先使用新函数名，兼容旧版本自动回退旧函数名。
    """
    func = getattr(ak, new_name, None)
    if callable(func):
        return func, new_name
    func = getattr(ak, old_name, None)
    if callable(func):
        return func, old_name
    return None, new_name


def _pick_first_column(columns: list[str], candidates: list[str]) -> Optional[str]:
    col_set = {str(c): c for c in columns}
    for cand in candidates:
        if cand in col_set:
            return col_set[cand]
    return None


def parse_csindex_hist_df(
    hist: Optional[pd.DataFrame],
) -> tuple[Optional[float], Optional[float], Optional[float], Optional[str]]:
    """
    解析中证指数历史行情 DataFrame（兼容 AkShare 新旧列名与升/降序日期），
    返回: (close_price, pe_ttm, pe_percentile, data_date_yyyy_mm_dd)
    """
    if hist is None or hist.empty:
        return None, None, None, None

    cols = list(hist.columns)
    date_col = _pick_first_column(cols, ["日期", "交易日期", "date", "trade_date"])
    close_col = _pick_first_column(cols, ["收盘", "收盘点位", "收盘价", "close"])
    pe_col = _pick_first_column(cols, ["滚动市盈率", "市盈率TTM", "市盈率(TTM)", "市盈率", "pe_ttm"])

    working = hist.copy()
    data_date: Optional[str] = None
    if date_col is not None:
        working["_parsed_dt"] = pd.to_datetime(working[date_col], errors="coerce")
        working = working.dropna(subset=["_parsed_dt"]).sort_values("_parsed_dt").reset_index(drop=True)
        if not working.empty:
            data_date = working["_parsed_dt"].iloc[-1].strftime("%Y-%m-%d")

    close_price = None
    if close_col is not None:
        close_series = pd.to_numeric(working[close_col], errors="coerce").dropna()
        if not close_series.empty:
            close_price = float(close_series.iloc[-1])

    pe_ttm = None
    pe_pct = None
    if pe_col is not None:
        pe_series = pd.to_numeric(working[pe_col], errors="coerce").dropna()
        pe_pos = pe_series[pe_series > 0]
        if not pe_series.empty:
            latest_pe = float(pe_series.iloc[-1])
            if latest_pe > 0 and not pe_pos.empty:
                pe_ttm = latest_pe
                pe_pct = float((pe_pos <= pe_ttm).mean())

    return close_price, pe_ttm, pe_pct, data_date


def parse_csindex_value_df(
    val_df: Optional[pd.DataFrame],
) -> tuple[Optional[float], Optional[str]]:
    """
    解析中证指数估值 DataFrame（兼容 AkShare 新旧列名，按日期升序后取最新一条），
    返回: (dividend_yield_decimal, data_date_yyyy_mm_dd)
    """
    if val_df is None or val_df.empty:
        return None, None

    cols = list(val_df.columns)
    date_col = _pick_first_column(cols, ["日期", "交易日期", "date", "trade_date"])
    working = val_df.copy()
    data_date: Optional[str] = None
    if date_col is not None:
        working["_parsed_dt"] = pd.to_datetime(working[date_col], errors="coerce")
        working = working.dropna(subset=["_parsed_dt"]).sort_values("_parsed_dt").reset_index(drop=True)
        if not working.empty:
            data_date = working["_parsed_dt"].iloc[-1].strftime("%Y-%m-%d")

    if working.empty:
        return None, data_date

    for div_col in ["股息率2", "股息率1", "股息率", "dividend_yield"]:
        if div_col in working.columns:
            series = pd.to_numeric(working[div_col], errors="coerce").dropna()
            if not series.empty:
                val = safe_float(series.iloc[-1])
                if val is not None and val > 0:
                    return (val / 100.0 if val > 0.5 else val), data_date
    return None, data_date


def merge_index_thermometer_fields(
    index_code: str,
    index_name: str,
    live_close: Optional[float],
    live_pe: Optional[float],
    live_pct: Optional[float],
    live_div: Optional[float],
    cached_row: Optional[tuple],
    now_iso: str,
    data_date: Optional[str] = None,
) -> tuple[IndexThermometer, bool, tuple]:
    """
    逐字段合并指数水温计数据：新值为空时保留旧好缓存与原字段时间戳，绝不把好缓存覆盖成空。
    cached_row 顺序: (close_price, pe_ttm, pe_10y_percentile, dividend_yield, temperature, eval_text, updated_at, close_updated_at, pe_updated_at, div_updated_at)
    """
    def _row_val(idx: int):
        return cached_row[idx] if cached_row is not None and len(cached_row) > idx else None

    cached_close = safe_float(_row_val(0))
    cached_pe = safe_float(_row_val(1))
    cached_pct = safe_float(_row_val(2))
    cached_div = safe_float(_row_val(3))
    cached_temp = safe_float(_row_val(4))
    cached_updated_at = str(_row_val(6)) if _row_val(6) else None
    cached_close_ts = str(_row_val(7)) if _row_val(7) else cached_updated_at
    cached_pe_ts = str(_row_val(8)) if _row_val(8) else cached_updated_at
    cached_div_ts = str(_row_val(9)) if _row_val(9) else cached_updated_at

    final_close = live_close if live_close is not None else cached_close
    close_ts = now_iso if live_close is not None else cached_close_ts

    pe_live_ok = live_pe is not None and live_pct is not None
    final_pe = live_pe if pe_live_ok else cached_pe
    final_pct = live_pct if pe_live_ok else cached_pct
    temperature = (final_pct * 100.0) if final_pct is not None else cached_temp
    pe_ts = now_iso if pe_live_ok else cached_pe_ts
    pe_is_cached = (not pe_live_ok) and (final_pe is not None or temperature is not None)

    final_div = live_div if live_div is not None else cached_div
    div_ts = now_iso if live_div is not None else cached_div_ts
    div_is_cached = (live_div is None) and (final_div is not None)

    any_live = (live_close is not None) or pe_live_ok or (live_div is not None)
    overall_updated_at = now_iso if any_live else cached_updated_at
    is_cached = pe_is_cached or div_is_cached

    if temperature is not None:
        if temperature < 30.0:
            status_badge = "❄️ 极度严寒"
            status_color = "#0969da"
            status_bg = "#ddf4ff"
            guidance = "估值处于历史大底（黄金击球区），安全边际极高，建议积极定投加仓"
        elif temperature < 50.0:
            status_badge = "🍃 清凉舒适"
            status_color = "#1a7f37"
            status_bg = "#dafbe1"
            guidance = "估值偏低舒适，性价比较高，适合分步稳健建仓"
        elif temperature < 70.0:
            status_badge = "⛅ 温和均衡"
            status_color = "#9a6700"
            status_bg = "#fff8c5"
            guidance = "估值合理适中，不宜追高，精选深度折价个股配置"
        elif temperature < 85.0:
            status_badge = "☀️ 偏暖微热"
            status_color = "#bf8700"
            status_bg = "#fff8c5"
            guidance = "估值分位偏高，建议严格执行低吸策略，逢高适度防守"
        else:
            status_badge = "🌋 盛夏过热"
            status_color = "#cf222e"
            status_bg = "#ffebe9"
            guidance = "估值处于历史顶部过热区，建议以防守和分批止盈为主"
        if pe_is_cached:
            status_badge = f"{status_badge} (PE缓存)"
    else:
        status_badge = "🌡️ 数据暂缺"
        status_color = "#586069"
        status_bg = "#f6f8fa"
        guidance = "指数数据暂缺，不影响个股监控结果"

    eval_text = f"{status_badge} - {guidance}"
    upsert_tuple = (
        index_code,
        index_name,
        final_close,
        final_pe,
        final_pct,
        final_div,
        temperature,
        eval_text,
        overall_updated_at or now_iso,
        close_ts,
        pe_ts,
        div_ts,
    )
    thermometer = IndexThermometer(
        index_code=index_code,
        index_name=index_name,
        close_price=final_close,
        pe_ttm=final_pe,
        pe_percentile=final_pct,
        dividend_yield=final_div,
        temperature=temperature,
        status_badge=status_badge,
        status_color=status_color,
        status_bg=status_bg,
        guidance=guidance,
        is_cached=is_cached,
        updated_at=overall_updated_at,
        close_updated_at=close_ts,
        pe_updated_at=pe_ts,
        div_updated_at=div_ts,
        pe_is_cached=pe_is_cached,
        div_is_cached=div_is_cached,
        data_date=data_date,
    )
    return thermometer, any_live, upsert_tuple


def fetch_index_thermometer(
    conn: sqlite3.Connection,
    index_code: str,
    index_name: str,
    warnings_out: Optional[list[str]] = None,
) -> IndexThermometer:
    """
    抓取中证指数(如中证红利000922、沪深300 000300)并按字段合并缓存，避免部分字段缺失覆盖好缓存。
    兼容 AkShare 1.20.44+ 更名后的 index_hist_csindex / index_value_csindex 与旧版接口名。
    """
    now = datetime.now().isoformat(timespec="seconds")
    cached_row = conn.execute(
        """
        SELECT close_price, pe_ttm, pe_10y_percentile, dividend_yield, temperature, eval_text, updated_at,
               close_updated_at, pe_updated_at, div_updated_at
        FROM index_snapshot WHERE index_code = ?
        """,
        (index_code,),
    ).fetchone()

    close_price = None
    pe_ttm = None
    pe_pct = None
    div_yield = None
    hist_date = None
    val_date = None

    hist_func, hist_func_name = _resolve_ak_csindex_func("index_hist_csindex", "stock_zh_index_hist_csindex")
    if hist_func is None:
        logger.warning("AkShare missing CSIndex history function for %s (%s)", index_code, index_name)
    else:
        try:
            start_date = (date.today() - timedelta(days=3650 + 10)).strftime("%Y%m%d")
            end_date = date.today().strftime("%Y%m%d")
            hist = hist_func(symbol=index_code, start_date=start_date, end_date=end_date)
            close_price, pe_ttm, pe_pct, hist_date = parse_csindex_hist_df(hist)
        except Exception as exc:
            logger.warning("Failed to fetch CSIndex history via %s for %s (%s): %s", hist_func_name, index_code, index_name, exc)

    val_func, val_func_name = _resolve_ak_csindex_func("index_value_csindex", "stock_zh_index_value_csindex")
    if val_func is None:
        logger.warning("AkShare missing CSIndex value function for %s (%s)", index_code, index_name)
    else:
        try:
            val_df = val_func(symbol=index_code)
            div_yield, val_date = parse_csindex_value_df(val_df)
        except Exception as exc:
            logger.warning("Failed to fetch CSIndex value via %s for %s (%s): %s", val_func_name, index_code, index_name, exc)

    data_date = hist_date or val_date
    thermometer, any_live, upsert_tuple = merge_index_thermometer_fields(
        index_code, index_name, close_price, pe_ttm, pe_pct, div_yield, cached_row, now, data_date=data_date
    )
    if warnings_out is not None:
        if thermometer.temperature is None:
            warnings_out.append(f"水温计缺失：{index_name}({index_code}) 历史估值数据拉取失败且无缓存，水温显示暂缺")
        elif thermometer.pe_is_cached or thermometer.div_is_cached:
            parts = []
            if thermometer.pe_is_cached:
                parts.append(f"PE沿用缓存({thermometer.pe_updated_at or '未知'})")
            if thermometer.div_is_cached:
                parts.append(f"股息率沿用缓存({thermometer.div_updated_at or '未知'})")
            warnings_out.append(f"水温计降级：{index_name}({index_code}) {'、'.join(parts)}")
        elif thermometer.dividend_yield is None:
            warnings_out.append(f"水温计部分缺失：{index_name}({index_code}) 股息率拉取失败且无缓存")
    if any_live:
        conn.execute(
            """
            INSERT INTO index_snapshot (
                index_code, index_name, close_price, pe_ttm, pe_10y_percentile,
                dividend_yield, temperature, eval_text, updated_at,
                close_updated_at, pe_updated_at, div_updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(index_code) DO UPDATE SET
                close_price = excluded.close_price,
                pe_ttm = excluded.pe_ttm,
                pe_10y_percentile = excluded.pe_10y_percentile,
                dividend_yield = excluded.dividend_yield,
                temperature = excluded.temperature,
                eval_text = excluded.eval_text,
                updated_at = excluded.updated_at,
                close_updated_at = excluded.close_updated_at,
                pe_updated_at = excluded.pe_updated_at,
                div_updated_at = excluded.div_updated_at
            """,
            upsert_tuple,
        )
        conn.commit()
    return thermometer


def assess_valuation_history_sufficiency(
    history: pd.DataFrame,
    primary_indicator: str,
    min_years: float = 3.0,
    min_samples_per_year: int = 18,
    max_gap_days: int = 400,
) -> tuple[bool, float, int, int, str]:
    """
    校验历史估值序列是否充足：同时检查跨度年限、最大时间缺口与采样密度。
    返回: (is_sufficient, span_years, valid_count, max_gap_days_found, reason)
    """
    if history is None or history.empty:
        return False, 0.0, 0, 0, "历史样本不足(数据为空)"

    col = "pb" if str(primary_indicator).startswith("PB") else "pe_ttm"
    if col not in history.columns or "trade_date" not in history.columns:
        return False, 0.0, 0, 0, "历史样本不足(缺少主看指标列)"

    working = history[["trade_date", col]].copy()
    working["dt"] = pd.to_datetime(working["trade_date"].astype(str), errors="coerce")
    working["val"] = pd.to_numeric(working[col], errors="coerce")
    working = working.dropna(subset=["dt", "val"]).drop_duplicates(subset=["dt"]).sort_values("dt").reset_index(drop=True)
    if working.empty:
        return False, 0.0, 0, 0, "历史样本不足(无有效数值)"

    valid_count = len(working)
    span_years = round(max(0.0, (working["dt"].iloc[-1] - working["dt"].iloc[0]).days / 365.25), 1)
    max_gap = int(working["dt"].diff().dt.days.dropna().max()) if valid_count >= 2 else 0

    if span_years < min_years:
        return False, span_years, valid_count, max_gap, f"历史样本不足(跨度仅{span_years:.1f}年)"
    if max_gap > max_gap_days:
        return False, span_years, valid_count, max_gap, f"历史样本不足(中间存在{max_gap}天大段缺口)"
    min_required = max(60, int(min(span_years, 10.0) * min_samples_per_year))
    if valid_count < min_required:
        return False, span_years, valid_count, max_gap, f"历史样本不足(有效样本仅{valid_count}条,密度偏低)"
    return True, span_years, valid_count, max_gap, ""


def compute_target_entry_price(
    strategy_mode: str,
    target_price_div: Optional[float],
    target_price_val: Optional[float],
) -> tuple[Optional[float], str]:
    """
    计算临界买入价并返回明确测算口径，缺腿时不隐瞒。
    """
    if target_price_div is not None and target_price_val is not None:
        if strategy_mode == "strict":
            return min(target_price_div, target_price_val), "双达标临界价"
        return target_price_val, "仅按估值测算(宽松模式)"
    if target_price_val is not None:
        return target_price_val, "仅按估值测算"
    if target_price_div is not None:
        return target_price_div, "仅按股息率测算"
    return None, "无法测算"


def fetch_market_thermometers(
    conn: sqlite3.Connection,
    warnings_out: Optional[list[str]] = None,
) -> list[IndexThermometer]:
    indices = [
        ("000922", "中证红利"),
        ("000300", "沪深300"),
    ]
    results = []
    for code, name in indices:
        thermometer = fetch_index_thermometer(conn, code, name, warnings_out=warnings_out)
        results.append(thermometer)
    return results


def build_valuation_reason(
    primary_indicator: str,
    primary_percentile: Optional[float],
    threshold: float,
    dividend_yield: Optional[float],
    dividend_threshold: float,
    strategy_mode: str,
    is_watch_candidate: bool,
    history_span_years: float = 10.0,
    lookback_years: int = 10,
    latest_primary_val: Optional[float] = None,
    is_trap: bool = False,
    is_data_stale: bool = False,
    short_history: bool = False,
    history_issue: str = "",
) -> str:
    metric_name = "PB" if str(primary_indicator).startswith("PB") else "PE"
    span_label = f"近{history_span_years:.1f}年分位" if 0 < history_span_years < (lookback_years - 0.5) else f"近{lookback_years}年分位"
    percentile_text = format_percent(primary_percentile) if primary_percentile is not None else "无数据"
    dividend_text = format_percent(dividend_yield) if dividend_yield is not None else "无数据"
    threshold_text = format_percent(threshold)
    dividend_threshold_text = format_percent(dividend_threshold)

    if latest_primary_val is not None and latest_primary_val <= 0:
        return f"当前{metric_name}为 {latest_primary_val:.2f}（亏损/非正值），不判定低估"
    if primary_percentile is None:
        return f"{metric_name}{span_label}缺失，暂无法判断低估"
    if short_history:
        return f"{metric_name}{span_label} {percentile_text}，但{history_issue or f'历史样本不足({history_span_years:.1f}年)'}，暂不进入重点观察"
    if primary_percentile > threshold:
        return f"{metric_name}{span_label} {percentile_text}，高于阈值 {threshold_text}"
    if strategy_mode == "strict":
        if dividend_yield is None:
            return f"{metric_name}{span_label} {percentile_text} 已达标，但股息率暂无法计算（现价或近期分红缺失）"
        if dividend_yield < dividend_threshold:
            return f"{metric_name}{span_label} {percentile_text} 已达标，但股息率 {dividend_text} 低于 {dividend_threshold_text}"
    if is_trap:
        return f"{metric_name}{span_label} {percentile_text} 与股息率 {dividend_text} 虽达标，但触发股息陷阱（支付率超100%），已拦截"
    if is_data_stale:
        return f"{metric_name}{span_label} {percentile_text} 与股息率 {dividend_text} 虽达标，但数据过期或日期错位，已拦截"
    if is_watch_candidate:
        return f"{metric_name}{span_label} {percentile_text}，股息率 {dividend_text}，进入重点观察区间"
    return f"{metric_name}{span_label} {percentile_text} 已达标，股息率 {dividend_text} 作为一般观察项"


def build_conclusion(is_watch_candidate: bool, strategy_mode: str, intercepted_reason: str = "") -> str:
    if is_watch_candidate:
        return "进入重点观察区间"
    if intercepted_reason:
        return f"暂缓观察（{intercepted_reason}）"
    if strategy_mode == "strict":
        return "未进入重点观察区间（严格条件）"
    return "暂未进入重点观察区间"


def evaluate_dividend_quality(
    consecutive_years: Optional[int],
    payout_ratio: Optional[float],
    div_yield_10y_percentile: Optional[float] = None,
    div_yield_10y_median: Optional[float] = None,
    has_dividend_data: bool = True,
    div_yield_span_years: Optional[float] = None,
) -> tuple[str, str, str, str, bool]:
    """
    评估分红质量与股息陷阱风险
    返回: (continuity_desc, payout_desc, div_hist_desc, quality_label, is_trap)
    """
    if consecutive_years is not None and consecutive_years > 0:
        continuity_desc = f"连续 {consecutive_years} 年分红"
    elif has_dividend_data:
        continuity_desc = "分红记录偏短/暂无"
    else:
        continuity_desc = "无有效分红数据"

    if payout_ratio is not None and payout_ratio > 0:
        pct_str = f"{payout_ratio:.1%}"
        if payout_ratio > 1.0:
            payout_desc = f"{pct_str} (⚠️ 掏空利润)"
        elif payout_ratio > 0.8:
            payout_desc = f"{pct_str} (⚡ 缓冲偏小)"
        elif payout_ratio >= 0.3:
            payout_desc = f"{pct_str} (💎 黄金区间)"
        else:
            payout_desc = f"{pct_str} (🌱 留存充裕)"
    else:
        payout_desc = "待测算"

    if div_yield_10y_percentile is not None:
        div_pct_str = f"{div_yield_10y_percentile:.1%}"
        if div_yield_span_years is not None and div_yield_span_years >= 9.5:
            span_txt = "自身近10年分位"
        elif div_yield_span_years is not None and div_yield_span_years > 0:
            span_txt = f"自身近{div_yield_span_years:.1f}年分位"
        else:
            span_txt = "自身历史分位"
        if div_yield_10y_percentile >= 0.8:
            div_hist_desc = f"{span_txt} {div_pct_str} (👑 极具吸引力)"
        elif div_yield_10y_percentile >= 0.6:
            div_hist_desc = f"{span_txt} {div_pct_str} (🌟 偏高吸引力)"
        elif div_yield_10y_percentile >= 0.4:
            div_hist_desc = f"{span_txt} {div_pct_str} (⛅ 历史适中)"
        else:
            div_hist_desc = f"{span_txt} {div_pct_str} (🌱 历史偏低位)"
    elif div_yield_span_years is not None and div_yield_span_years > 0:
        div_hist_desc = f"股息分位样本不足({div_yield_span_years:.1f}年)"
    else:
        div_hist_desc = "自身历史分位待测"

    is_trap = bool(payout_ratio is not None and payout_ratio > 1.0)

    if is_trap:
        quality_label = "🚨 警惕股息陷阱（支付率超 100%，利润难以为继）"
    elif not has_dividend_data and not consecutive_years:
        quality_label = "⚪ 分红数据不足（待核实）"
    elif consecutive_years is not None and consecutive_years >= 10 and payout_ratio is not None and 0.3 <= payout_ratio <= 0.8:
        quality_label = "🛡️ 优质高息 · 黄金分红（排雷满分）"
    elif consecutive_years is not None and consecutive_years >= 5:
        quality_label = "🛡️ 持续回馈 · 排雷正常"
    else:
        quality_label = "🛡️ 排雷正常"

    return continuity_desc, payout_desc, div_hist_desc, quality_label, is_trap


def build_summary(
    conn: sqlite3.Connection,
    symbols: list[SymbolRecord],
    lookback_years: int,
    threshold: float,
    dividend_threshold: float,
    strategy_mode: str,
    warnings_out: Optional[list[str]] = None,
    prefetched_industries: Optional[dict[str, str]] = None,
) -> pd.DataFrame:
    start_date = (date.today() - timedelta(days=lookback_years * 365 + 10)).strftime("%Y%m%d")
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    symbol_codes = [s.symbol_code for s in symbols]
    batch_quotes = fetch_sina_quotes_map(symbol_codes)
    if prefetched_industries is not None:
        batch_industries = dict(prefetched_industries)
        missing_codes = [c for c in symbol_codes if not batch_industries.get(c)]
        if missing_codes:
            batch_industries.update(fetch_eastmoney_industry_map(missing_codes))
    else:
        batch_industries = fetch_eastmoney_industry_map(symbol_codes)

    missing_industry_names: list[str] = []
    cached_industry_names: list[str] = []
    cached_price_names: list[str] = []
    cached_div_names: list[str] = []
    missing_hist_names: list[str] = []

    for symbol in symbols:
        (
            cached_industry,
            cached_price,
            cached_price_trade_date,
            _cached_dividend_yield,
            cached_dividend_ttm,
            cached_dividend_updated_at,
            cached_consecutive_years,
            cached_div_10y_pct,
            cached_div_10y_median,
            cached_div_pct_start,
            cached_div_pct_end,
            cached_div_pct_size,
            cached_div_pct_span,
        ) = load_symbol_snapshot(conn, symbol.symbol_code)

        live_industry = batch_industries.get(symbol.symbol_code) or fetch_industry(symbol.symbol_code)
        industry = live_industry or cached_industry
        if not live_industry and cached_industry:
            cached_industry_names.append(f"{symbol.display_name}({symbol.symbol_code})")
        elif not industry:
            logger.warning("Industry data missing for %s (%s); primary indicator falls back to stock name keywords", symbol.display_name, symbol.symbol_code)
            missing_industry_names.append(f"{symbol.display_name}({symbol.symbol_code})")
        primary_indicator = suggest_primary_indicator(symbol.display_name, industry)

        live_price, live_price_trade_date, price_source = fetch_current_price(
            symbol.symbol_code,
            batch_quotes=batch_quotes,
            fallback_ref_price=cached_price,
            warnings_out=warnings_out,
        )
        price_from_cache = live_price is None
        if price_from_cache and cached_price is not None:
            logger.warning("Using cached price for %s: %.2f (date=%s)", symbol.symbol_code, cached_price, cached_price_trade_date)
            cached_price_names.append(f"{symbol.display_name}({symbol.symbol_code})")
        current_price = live_price if live_price is not None else cached_price
        price_trade_date = live_price_trade_date if live_price is not None else cached_price_trade_date

        div_records = fetch_clean_dividend_records(symbol.symbol_code)
        _live_div_yield, live_dividend_ttm, live_div_updated_at, live_consec_years = fetch_dividend_metrics(
            symbol.symbol_code, current_price, div_records=div_records, warnings_out=warnings_out
        )
        # 仅当本次分红接口为空时才回退缓存 TTM 分红；股息率始终按当前现价重新计算
        div_from_cache = False
        if live_dividend_ttm is not None:
            dividend_ttm = live_dividend_ttm
            dividend_updated_at = live_div_updated_at
            consecutive_years = live_consec_years
        elif not div_records.empty:
            # 接口正常返回但近 410 天内无已实施分红，不再拿旧缓存冒充
            dividend_ttm = None
            dividend_updated_at = live_div_updated_at
            consecutive_years = live_consec_years
        else:
            dividend_ttm = cached_dividend_ttm
            dividend_updated_at = cached_dividend_updated_at
            consecutive_years = cached_consecutive_years
            if cached_dividend_ttm is not None:
                div_from_cache = True
                logger.warning("Using cached TTM dividend for %s: %.4f (updated=%s)", symbol.symbol_code, cached_dividend_ttm, cached_dividend_updated_at)
                cached_div_names.append(f"{symbol.display_name}({symbol.symbol_code})")

        if dividend_ttm is not None and dividend_ttm > 0 and current_price is not None and current_price > 0:
            dividend_yield = float(dividend_ttm / current_price)
        else:
            dividend_yield = None

        live_div_10y_pct = None
        live_div_10y_median = None
        live_div_start = None
        live_div_end = None
        live_div_size = 0
        live_div_span = 0.0
        if current_price and dividend_ttm:
            (
                live_div_10y_pct,
                live_div_10y_median,
                live_div_start,
                live_div_end,
                live_div_size,
                live_div_span,
            ) = fetch_dividend_yield_percentile(
                symbol.symbol_code, current_price, dividend_ttm, div_records=div_records
            )

        if live_div_10y_pct is not None:
            div_10y_pct = live_div_10y_pct
            div_10y_median = live_div_10y_median
            div_pct_start = live_div_start
            div_pct_end = live_div_end
            div_pct_size = live_div_size
            div_pct_span = live_div_span
        elif live_div_size > 0 and live_div_span < 3.0:
            # 实测样本确实不足/过旧，不回退旧缓存冒充
            div_10y_pct = None
            div_10y_median = None
            div_pct_start = live_div_start
            div_pct_end = live_div_end
            div_pct_size = live_div_size
            div_pct_span = live_div_span
        else:
            div_10y_pct = cached_div_10y_pct
            div_10y_median = cached_div_10y_median
            div_pct_start = cached_div_pct_start
            div_pct_end = cached_div_pct_end
            div_pct_size = cached_div_pct_size
            div_pct_span = cached_div_pct_span

        div_pct_range = f"{div_pct_start}~{div_pct_end}" if (div_pct_start and div_pct_end) else ""

        has_fresh_snapshot = (
            bool(live_industry)
            or (not price_from_cache)
            or (not div_records.empty)
            or (live_div_10y_pct is not None)
        )
        if has_fresh_snapshot:
            upsert_symbol_snapshot(
                conn,
                symbol.symbol_code,
                industry,
                current_price,
                price_trade_date,
                dividend_yield,
                dividend_ttm,
                dividend_updated_at,
                consecutive_years,
                div_10y_pct,
                div_10y_median,
                div_pct_start,
                div_pct_end,
                div_pct_size,
                div_pct_span,
            )

        has_dividend_data = (dividend_ttm is not None) or (dividend_yield is not None)
        history = load_symbol_history(conn, symbol.symbol_code, start_date)
        if history.empty:
            missing_hist_names.append(f"{symbol.display_name}({symbol.symbol_code})")
            primary_percentile = None
            dividend_ok = dividend_passes_threshold(dividend_yield, dividend_threshold)
            is_watch_candidate = False
            continuity_desc, payout_desc, div_hist_desc, quality_label, is_trap = evaluate_dividend_quality(
                consecutive_years, None, div_10y_pct, div_10y_median, has_dividend_data=has_dividend_data, div_yield_span_years=div_pct_span
            )
            status_parts = []
            if symbol.is_deduplicated:
                status_parts.append("重复代码已去重")
            if price_from_cache and current_price is not None:
                status_parts.append("沿用缓存(现价)")
            if div_from_cache:
                status_parts.append("沿用缓存(分红)")
            if not price_trade_date:
                status_parts.append("⚠️现价日期缺失")
            status_parts.append("⚠️估值历史缺失")
            rows.append(
                {
                    "generated_at": generated_at,
                    "display_name": symbol.display_name,
                    "symbol_code": symbol.symbol_code,
                    "industry": industry,
                    "primary_indicator": primary_indicator,
                    "price_source": "cache" if price_from_cache else price_source,
                    "price_trade_date": price_trade_date,
                    "latest_trade_date": None,
                    "history_span_years": 0.0,
                    "data_status": "；".join(status_parts),
                    "current_price": current_price,
                    "pe_ttm": None,
                    "pe_ttm_10y_percentile": None,
                    "pb": None,
                    "pb_10y_percentile": None,
                    "dividend_yield": dividend_yield,
                    "dividend_ttm": dividend_ttm,
                    "dividend_updated_at": dividend_updated_at,
                    "dividend_pass": dividend_ok,
                    "consecutive_dividend_years": consecutive_years,
                    "dividend_payout_ratio": None,
                    "dividend_yield_10y_percentile": div_10y_pct,
                    "dividend_yield_10y_median": div_10y_median,
                    "div_pct_range": div_pct_range,
                    "div_pct_sample_size": div_pct_size,
                    "div_pct_span_years": div_pct_span,
                    "dividend_continuity_desc": continuity_desc,
                    "dividend_payout_desc": payout_desc,
                    "dividend_hist_desc": div_hist_desc,
                    "dividend_quality_label": quality_label,
                    "is_dividend_trap": is_trap,
                    "主指标近10年分位": primary_percentile,
                    "is_watch_candidate": is_watch_candidate,
                    "低估判断依据": build_valuation_reason(
                        primary_indicator,
                        primary_percentile,
                        threshold,
                        dividend_yield,
                        dividend_threshold,
                        strategy_mode,
                        is_watch_candidate,
                        history_span_years=0.0,
                        lookback_years=lookback_years,
                        is_data_stale=True,
                    ),
                    "综合低估结论": build_conclusion(is_watch_candidate, strategy_mode, intercepted_reason="估值数据缺失"),
                    "sample_size": 0,
                    "target_entry_price": None,
                    "target_price_basis": "无法测算",
                    "target_price_div": None,
                    "target_price_val": None,
                    "price_gap_pct": None,
                    "bottleneck_reason": "历史估值数据缺失",
                }
            )
            continue

        history = history.sort_values("trade_date").reset_index(drop=True)
        latest_trade_date = str(history.iloc[-1]["trade_date"])
        is_hist_sufficient, history_span_years, _valid_cnt, _max_gap, history_issue = assess_valuation_history_sufficiency(
            history, primary_indicator
        )
        short_history = not is_hist_sufficient

        pe_series = pd.to_numeric(history["pe_ttm"], errors="coerce")
        pb_series = pd.to_numeric(history["pb"], errors="coerce")
        pe_non_null = pe_series.dropna()
        pb_non_null = pb_series.dropna()
        pe_clean = pe_non_null[pe_non_null > 0]
        pb_clean = pb_non_null[pb_non_null > 0]
        latest_pe = safe_float(pe_non_null.iloc[-1]) if not pe_non_null.empty else None
        latest_pb = safe_float(pb_non_null.iloc[-1]) if not pb_non_null.empty else None
        pe_percentile = percentile_of_current(pe_series)
        pb_percentile = percentile_of_current(pb_series)
        primary_percentile = primary_indicator_percentile(primary_indicator, pe_percentile, pb_percentile)
        latest_primary_val = latest_pb if str(primary_indicator).startswith("PB") else latest_pe
        dividend_ok = dividend_passes_threshold(dividend_yield, dividend_threshold)
        primary_ok = primary_percentile is not None and primary_percentile <= threshold

        # 数据新鲜度与日期对齐校验
        price_age = days_since_yyyymmdd(price_trade_date)
        val_age = days_since_yyyymmdd(latest_trade_date)
        p_dt = pd.to_datetime(str(price_trade_date), errors="coerce") if price_trade_date else pd.NaT
        v_dt = pd.to_datetime(latest_trade_date, errors="coerce") if latest_trade_date else pd.NaT
        date_gap = abs((p_dt - v_dt).days) if pd.notna(p_dt) and pd.notna(v_dt) else None
        is_data_stale = (
            price_age is None
            or price_age > 14
            or (price_from_cache and price_age > 5)
            or val_age is None
            or val_age > 14
            or (date_gap is not None and date_gap > 15)
        )

        status_parts = []
        if symbol.is_deduplicated:
            status_parts.append("重复代码已去重")
        if price_from_cache and current_price is not None:
            status_parts.append("沿用缓存(现价)")
        if div_from_cache:
            status_parts.append("沿用缓存(分红)")
        if not price_trade_date:
            status_parts.append("⚠️现价日期缺失")
        elif is_data_stale:
            status_parts.append(f"⚠️数据过期/错位(价:{price_trade_date or '无'},估:{latest_trade_date or '无'})")
        if short_history:
            status_parts.append(history_issue or f"历史样本不足({history_span_years:.1f}年)")
        data_status = "；".join(status_parts) if status_parts else "正常"

        # 股利支付率与分红排雷评估
        payout_ratio = None
        if dividend_yield is not None and latest_pe is not None and latest_pe > 0:
            payout_ratio = float(dividend_yield * latest_pe)

        continuity_desc, payout_desc, div_hist_desc, quality_label, is_trap = evaluate_dividend_quality(
            consecutive_years, payout_ratio, div_10y_pct, div_10y_median, has_dividend_data=has_dividend_data, div_yield_span_years=div_pct_span
        )

        # 综合判定与安全闸门拦截
        if strategy_mode == "strict":
            base_ok = bool(primary_ok and dividend_ok is True)
        else:
            base_ok = bool(primary_ok)
        is_watch_candidate = bool(base_ok and (not is_trap) and (not is_data_stale) and (not short_history))

        intercepted_reason = ""
        if base_ok and not is_watch_candidate:
            if is_trap:
                intercepted_reason = "股息陷阱拦截"
            elif is_data_stale:
                intercepted_reason = "数据过期/错位"
            elif short_history:
                intercepted_reason = history_issue or "历史样本不足"

        # 双达标临界买入价测算（明确标注测算口径，缺腿时不隐瞒）
        target_price_div = None
        if dividend_ttm and dividend_ttm > 0 and dividend_threshold > 0:
            target_price_div = float(dividend_ttm / dividend_threshold)

        target_price_val = None
        if current_price and current_price > 0:
            if str(primary_indicator).startswith("PB") and not pb_clean.empty and latest_pb is not None and latest_pb > 0:
                pb_target_val = float(pb_clean.quantile(threshold))
                target_price_val = float(current_price * (pb_target_val / latest_pb))
            elif not pe_clean.empty and latest_pe is not None and latest_pe > 0:
                pe_target_val = float(pe_clean.quantile(threshold))
                target_price_val = float(current_price * (pe_target_val / latest_pe))

        target_entry_price, target_price_basis = compute_target_entry_price(
            strategy_mode, target_price_div, target_price_val
        )

        price_gap_pct = None
        if target_entry_price is not None and current_price and current_price > 0:
            price_gap_pct = float((target_entry_price - current_price) / current_price)

        threshold_pct_str = f"{threshold:.0%}"
        div_threshold_pct_str = f"{dividend_threshold:.1%}"
        bottleneck_reason = ""
        if not is_watch_candidate:
            if latest_primary_val is not None and latest_primary_val <= 0:
                metric_lbl = "PB" if str(primary_indicator).startswith("PB") else "PE"
                bottleneck_reason = f"当前{metric_lbl}为负/非正({latest_primary_val:.2f})，暂不判定低估"
            elif short_history:
                bottleneck_reason = history_issue or f"历史估值样本不足({history_span_years:.1f}年)"
            elif base_ok and is_trap:
                bottleneck_reason = "触发股息陷阱（支付率超100%），已拦截进入观察池"
            elif base_ok and is_data_stale:
                bottleneck_reason = f"数据过期或日期错位({price_trade_date or '无'}/{latest_trade_date or '无'})，待刷新"
            elif primary_ok and not dividend_ok:
                div_str = f"{dividend_yield:.2%}" if dividend_yield is not None else "无"
                bottleneck_reason = f"估值分位已达标({primary_percentile:.1%})，主要等股息率达标至{div_threshold_pct_str}(当前{div_str})"
            elif dividend_ok and not primary_ok:
                pct_str = f"{primary_percentile:.1%}" if primary_percentile is not None else "缺失"
                bottleneck_reason = f"股息率达标({dividend_yield:.2%})，主要等估值分位回调至{threshold_pct_str}以内(当前{pct_str})"
            else:
                pct_str = f"{primary_percentile:.1%}" if primary_percentile is not None else "缺失"
                div_str = f"{dividend_yield:.2%}" if dividend_yield is not None else "无"
                bottleneck_reason = f"估值分位({pct_str})与股息率({div_str})均未达标(需≤{threshold_pct_str}且≥{div_threshold_pct_str})"

        rows.append(
            {
                "generated_at": generated_at,
                "display_name": symbol.display_name,
                "symbol_code": symbol.symbol_code,
                "industry": industry,
                "primary_indicator": primary_indicator,
                "price_source": "cache" if price_from_cache else price_source,
                "price_trade_date": price_trade_date,
                "latest_trade_date": latest_trade_date,
                "history_span_years": history_span_years,
                "data_status": data_status,
                "current_price": current_price,
                "pe_ttm": latest_pe,
                "pe_ttm_10y_percentile": pe_percentile,
                "pb": latest_pb,
                "pb_10y_percentile": pb_percentile,
                "dividend_yield": dividend_yield,
                "dividend_ttm": dividend_ttm,
                "dividend_updated_at": dividend_updated_at,
                "dividend_pass": dividend_ok,
                "consecutive_dividend_years": consecutive_years,
                "dividend_payout_ratio": payout_ratio,
                "dividend_yield_10y_percentile": div_10y_pct,
                "dividend_yield_10y_median": div_10y_median,
                "div_pct_range": div_pct_range,
                "div_pct_sample_size": div_pct_size,
                "div_pct_span_years": div_pct_span,
                "dividend_continuity_desc": continuity_desc,
                "dividend_payout_desc": payout_desc,
                "dividend_hist_desc": div_hist_desc,
                "dividend_quality_label": quality_label,
                "is_dividend_trap": is_trap,
                "主指标近10年分位": primary_percentile,
                "is_watch_candidate": is_watch_candidate,
                "低估判断依据": build_valuation_reason(
                    primary_indicator,
                    primary_percentile,
                    threshold,
                    dividend_yield,
                    dividend_threshold,
                    strategy_mode,
                    is_watch_candidate,
                    history_span_years=history_span_years,
                    lookback_years=lookback_years,
                    latest_primary_val=latest_primary_val,
                    is_trap=is_trap,
                    is_data_stale=is_data_stale,
                    short_history=short_history,
                    history_issue=history_issue,
                ),
                "综合低估结论": build_conclusion(is_watch_candidate, strategy_mode, intercepted_reason=intercepted_reason),
                "sample_size": int(max(len(pe_clean), len(pb_clean))),
                "target_entry_price": target_entry_price,
                "target_price_basis": target_price_basis,
                "target_price_div": target_price_div,
                "target_price_val": target_price_val,
                "price_gap_pct": price_gap_pct,
                "bottleneck_reason": bottleneck_reason,
            }
        )

    if warnings_out is not None:
        if missing_industry_names:
            sample_txt = "、".join(missing_industry_names[:5]) + (" 等" if len(missing_industry_names) > 5 else "")
            warnings_out.append(
                f"行业数据缺失：本轮 {len(missing_industry_names)} 只股票所属行业为空（{sample_txt}），主看指标仅按名称关键词判断"
            )
        if cached_industry_names:
            sample_txt = "、".join(cached_industry_names[:5]) + (" 等" if len(cached_industry_names) > 5 else "")
            warnings_out.append(f"行业沿用缓存：本轮 {len(cached_industry_names)} 只股票行业接口失败，已沿用历史缓存（{sample_txt}）")
        if cached_price_names:
            sample_txt = "、".join(cached_price_names[:5]) + (" 等" if len(cached_price_names) > 5 else "")
            warnings_out.append(f"现价沿用缓存：本轮 {len(cached_price_names)} 只股票实时/日线现价不可用，已沿用缓存（{sample_txt}）")
        if cached_div_names:
            sample_txt = "、".join(cached_div_names[:5]) + (" 等" if len(cached_div_names) > 5 else "")
            warnings_out.append(f"分红沿用缓存：本轮 {len(cached_div_names)} 只股票分红接口无数据，已沿用缓存 TTM 分红（{sample_txt}）")
        if missing_hist_names:
            sample_txt = "、".join(missing_hist_names[:5]) + (" 等" if len(missing_hist_names) > 5 else "")
            warnings_out.append(f"估值历史缺失：本轮 {len(missing_hist_names)} 只股票无可用历史估值数据（{sample_txt}）")

    summary = pd.DataFrame(rows)
    if summary.empty:
        return summary

    summary["pe_below_20pct"] = summary["pe_ttm_10y_percentile"].notna() & (summary["pe_ttm_10y_percentile"] <= threshold)
    summary["pb_below_20pct"] = summary["pb_10y_percentile"].notna() & (summary["pb_10y_percentile"] <= threshold)
    summary["min_percentile"] = summary[["pe_ttm_10y_percentile", "pb_10y_percentile"]].min(axis=1, skipna=True)
    summary = summary.sort_values(
        by=["is_watch_candidate", "主指标近10年分位", "dividend_yield", "display_name"],
        ascending=[False, True, False, True],
    )
    return summary


def format_optional_bool(value: Optional[bool]) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    return "是" if bool(value) else "否"


def format_percent(value: Optional[float]) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    return f"{value:.2%}"


def format_metric(value: Optional[float]) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    return f"{value:.2f}"


def _merge_run_warnings(
    pool_warnings: Optional[list[str]] = None,
    run_warnings: Optional[list[str]] = None,
) -> tuple[list[str], bool]:
    merged: list[str] = []
    seen: set[str] = set()
    has_pool = bool(pool_warnings)
    for item in (pool_warnings or []) + (run_warnings or []):
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            merged.append(text)
    return merged, has_pool


def save_reports(
    summary: pd.DataFrame,
    output_dir: Path,
    threshold: float,
    dividend_threshold: float,
    strategy_mode: str,
    lookback_years: int = 10,
    pool_warnings: Optional[list[str]] = None,
    run_warnings: Optional[list[str]] = None,
) -> tuple[Path, Path, Path]:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    csv_path = output_dir / "latest_valuation.csv"
    html_path = output_dir / "latest_valuation.html"
    alerts_path = output_dir / "alerts.csv"

    rename_map = {
        "generated_at": "报表生成时间",
        "display_name": "股票名称",
        "symbol_code": "股票代码",
        "industry": "所属行业",
        "primary_indicator": "建议主看指标",
        "price_source": "现价来源",
        "price_trade_date": "现价交易日",
        "latest_trade_date": "估值最新日期",
        "history_span_years": "历史样本年限",
        "data_status": "数据状态",
        "current_price": "当前价格",
        "pe_ttm": "当前滚动市盈率",
        "pe_ttm_10y_percentile": f"滚动市盈率近{lookback_years}年分位",
        "pb": "当前市净率",
        "pb_10y_percentile": f"市净率近{lookback_years}年分位",
        "dividend_yield": "当前股息率",
        "dividend_ttm": "近410天每股分红",
        "dividend_updated_at": "股息数据更新日",
        "dividend_pass": "股息率是否达标",
        "consecutive_dividend_years": "连续分红年数",
        "dividend_payout_ratio": "股利支付率",
        "dividend_yield_10y_percentile": "股息率历史分位",
        "dividend_yield_10y_median": "股息率历史中位数",
        "div_pct_range": "股息分位样本区间",
        "div_pct_sample_size": "股息分位样本数",
        "div_pct_span_years": "股息分位样本年限",
        "dividend_continuity_desc": "分红连续性说明",
        "dividend_payout_desc": "股利支付率评估",
        "dividend_hist_desc": "股息率历史位置",
        "dividend_quality_label": "分红排雷评估",
        "is_dividend_trap": "是否股息陷阱",
        "sample_size": "有效样本数",
        "pe_below_20pct": "滚动市盈率是否低估",
        "pb_below_20pct": "市净率是否低估",
        "主指标近10年分位": f"建议主看指标近{lookback_years}年分位",
        "is_watch_candidate": "是否进入重点观察区间",
        "min_percentile": "市盈率市净率较低分位",
        "低估判断依据": "低估判断依据",
        "综合低估结论": "综合低估结论",
        "target_entry_price": "临界买入价",
        "target_price_basis": "临界价测算口径",
        "target_price_div": "股息达标临界价",
        "target_price_val": "估值达标临界价",
        "price_gap_pct": "距临界价幅度",
        "bottleneck_reason": "观察瓶颈说明",
    }
    csv_df = summary.rename(columns=rename_map)
    if "报表生成时间" not in csv_df.columns:
        csv_df.insert(0, "报表生成时间", generated_at)

    ordered_cols = list(rename_map.values())
    present_ordered = [c for c in ordered_cols if c in csv_df.columns]
    csv_df = csv_df[present_ordered].copy()

    for col in [
        "报表生成时间",
        "所属行业",
        "建议主看指标",
        "现价来源",
        "现价交易日",
        "估值最新日期",
        "数据状态",
        "低估判断依据",
        "综合低估结论",
        "股息数据更新日",
        "股息分位样本区间",
        "分红连续性说明",
        "股利支付率评估",
        "股息率历史位置",
        "分红排雷评估",
        "临界价测算口径",
        "观察瓶颈说明",
    ]:
        if col in csv_df.columns:
            csv_df[col] = csv_df[col].fillna("")
    for col in ["滚动市盈率是否低估", "市净率是否低估", "是否进入重点观察区间", "股息率是否达标", "是否股息陷阱"]:
        if col in csv_df.columns:
            csv_df[col] = csv_df[col].map(format_optional_bool)

    try:
        csv_df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    except PermissionError:
        csv_path = output_dir / f"latest_valuation_{timestamp}.csv"
        csv_df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    display_df = csv_df.copy()
    for col in [
        f"滚动市盈率近{lookback_years}年分位",
        f"市净率近{lookback_years}年分位",
        f"建议主看指标近{lookback_years}年分位",
        "市盈率市净率较低分位",
        "当前股息率",
        "距临界价幅度",
        "股利支付率",
        "股息率历史分位",
        "股息率历史中位数",
    ]:
        if col in display_df.columns:
            display_df[col] = display_df[col].map(format_percent)
    if "连续分红年数" in display_df.columns:
        display_df["连续分红年数"] = display_df["连续分红年数"].map(lambda v: f"{int(v)}年" if pd.notna(v) and v is not None and str(v) != "" else "")
    for col in ["当前价格", "当前滚动市盈率", "当前市净率", "近410天每股分红", "临界买入价", "股息达标临界价", "估值达标临界价"]:
        if col in display_df.columns:
            display_df[col] = display_df[col].map(format_metric)

    all_warnings, has_pool_warnings = _merge_run_warnings(pool_warnings, run_warnings)
    warnings_html = ""
    if all_warnings:
        warn_title = (
            f"⚠️ 本轮运行警告（含股票池校验提醒，共 {len(all_warnings)} 条）："
            if has_pool_warnings
            else f"⚠️ 本轮运行警告（共 {len(all_warnings)} 条）："
        )
        items_html = "".join(f"<li>{html_lib.escape(w)}</li>" for w in all_warnings)
        warnings_html = f"""
        <div style="background: #fff8c5; border: 1px solid #d4a72c; padding: 10px 14px; margin: 10px 0; border-radius: 6px; color: #7a4f01;">
          <b>{warn_title}</b>
          <ul style="margin: 6px 0 0 18px; padding: 0;">{items_html}</ul>
        </div>
        """

    html_table = display_df.to_html(index=False, escape=True)
    html = f"""
    <html>
      <head>
        <meta charset=\"utf-8\" />
        <style>
          body {{ font-family: Arial, sans-serif; padding: 16px; }}
          table {{ border-collapse: collapse; width: 100%; }}
          th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
          th {{ background: #f5f5f5; }}
        </style>
      </head>
      <body>
        <h2>股票池高股息估值观察（数据底稿宽表）</h2>
        <p>生成时间：{generated_at} ｜ 正式阅读结果请以 valuation_card.html / valuation_card.png 为准</p>
        <p>数据口径：近410天已实施分红（防跨年重叠去重） ｜ 主指标阈值：近 {lookback_years} 年分位 ≤ {threshold:.0%}；股息率阈值：≥ {dividend_threshold:.1%}；模式：{html_lib.escape(strategy_mode)}</p>
        {warnings_html}
        {html_table}
      </body>
    </html>
    """
    try:
        html_path.write_text(html, encoding="utf-8")
    except PermissionError:
        html_path = output_dir / f"latest_valuation_{timestamp}.html"
        html_path.write_text(html, encoding="utf-8")

    alerts = csv_df[csv_df["是否进入重点观察区间"] == "是"].copy()
    try:
        alerts.to_csv(alerts_path, index=False, encoding="utf-8-sig")
    except PermissionError:
        alerts_path = output_dir / f"alerts_{timestamp}.csv"
        alerts.to_csv(alerts_path, index=False, encoding="utf-8-sig")
    return csv_path, html_path, alerts_path


def get_entry_analysis(
    code: str,
    name: str,
    pb: Optional[float],
    pb_pct: Optional[float],
    pe: Optional[float],
    pe_pct: Optional[float],
    div_yield: Optional[float],
) -> dict:
    stock_profiles = {
        # 第一梯队（核心底仓级）
        "600900": {
            "tier": 1,
            "rank": 1,
            "tag": "水电印钞机 · 类永续债",
            "moat": "长江干流水电绝对垄断，来水即现金，分红确定性极高",
            "strategy": "回调进入低估击球区即是长线核心底仓配置良机。",
        },
        "600941": {
            "tier": 1,
            "rank": 1,
            "tag": "通信霸主 · 垄断现金奶牛",
            "moat": "移动通信护城河极深，自由现金流充沛，分红派息率稳步兑现",
            "strategy": "长线收息压舱石，达标区间可分批吸纳作为核心底仓。",
        },
        "600036": {
            "tier": 1,
            "rank": 2,
            "tag": "零售之王 · 攻守兼备",
            "moat": "零售银行护城河深厚，资产质量与ROE领先同业，兼顾稳健股息与修复弹性",
            "strategy": "破净及低分位区间具备极高性价比，适合中长线分步建仓。",
        },
        "601939": {
            "tier": 1,
            "rank": 2,
            "tag": "国有大行 · 高息压舱石",
            "moat": "国有大行核心资产，经营极度稳健，长期分红记录扎实",
            "strategy": "波动小、防御属性强，适合作为类固收底仓长期持有吃息。",
        },
        "601088": {
            "tier": 1,
            "rank": 2,
            "tag": "煤电运一体 · 高息标杆",
            "moat": "煤电运一体化大幅平滑煤价周期，现金流极强，长期高比例分红标杆",
            "strategy": "深度回调至低估高息区时安全垫深厚，适合分批底仓布局。",
        },
        "600377": {
            "tier": 1,
            "rank": 2,
            "tag": "核心路产 · 现金奶牛",
            "moat": "坐拥长三角黄金车流通道，通行费现金流稳定，连续二十余年分红",
            "strategy": "典型弱周期防御收息标的，达标后适合逢低分批配置。",
        },
        "600674": {
            "tier": 1,
            "rank": 3,
            "tag": "优质水电 · 稳健现金流",
            "moat": "核心参股雅砻江水电，成本低廉、现金流稳健，兼具防御与长久期属性",
            "strategy": "随估值回落至低位分批建仓，与长江电力互补配置。",
        },
        "000333": {
            "tier": 1,
            "rank": 3,
            "tag": "白电龙头 · 全球化现金牛",
            "moat": "家电全品类与全球化绝对龙头，高ROE且账面现金充裕，分红持续性强",
            "strategy": "消费制造核心资产，低估值高息区间适合逢跌分批布局。",
        },
        "000651": {
            "tier": 1,
            "rank": 3,
            "tag": "超高股息 · 家电现金牛",
            "moat": "空调寡头之一，账面现金充沛，历史派息慷慨、股息保护垫厚",
            "strategy": "高息防御属性突出，适合在低估值区间逢回调分批吸纳。",
        },
        # 第二梯队（观察与分散配置级）
        "601006": {
            "tier": 2,
            "rank": 4,
            "tag": "类固收 · 煤运垄断专线",
            "moat": "西煤东运核心重载通道，连续二十年稳定派息，需关注运量对盈利的阶段影响",
            "strategy": "可作为高息类固收品种看待，适合逢低分批网格挂单。",
        },
        "600018": {
            "tier": 2,
            "rank": 4,
            "tag": "港口龙头 · 航运枢纽收息",
            "moat": "全球集装箱吞吐量第一大港，区位垄断优势显著，现金流与分红稳健",
            "strategy": "贸易弱周期基础设施，达标后可小步分批配置分散组合风险。",
        },
        "600938": {
            "tier": 2,
            "rank": 5,
            "tag": "低桶油成本 · 能源高息龙头",
            "moat": "桶油开采成本全球领先，储量寿期长、现金流强劲，但受国际油价波动影响",
            "strategy": "留意油价周期位置，低分位高股息时适合分步逆向配置。",
        },
        "600887": {
            "tier": 2,
            "rank": 5,
            "tag": "乳业寡头 · 必选消费高息",
            "moat": "国内乳制品双寡头龙头，渠道壁垒深厚，弱周期必选消费现金流稳定",
            "strategy": "与金融能源周期低相关，适合在低估值高息位作为消费防御仓配置。",
        },
        "000895": {
            "tier": 2,
            "rank": 5,
            "tag": "肉制品龙头 · 高比例派息",
            "moat": "屠宰与肉制品行业龙头，轻资本开支、历史上常年保持高比例现金分红",
            "strategy": "必选消费收息补充品种，达标后适合逢低分批轻仓配置。",
        },
        "601928": {
            "tier": 2,
            "rank": 5,
            "tag": "低负债高现金 · 教材刚需",
            "moat": "区域教材教辅出版发行垄断，账面净现金极其充裕，业务受宏观经济影响极小",
            "strategy": "纯内需防御品种，回调至估值低位且高息达标时可稳健配置。",
        },
    }

    if code in stock_profiles:
        profile = stock_profiles[code]
        metric_parts = []
        if div_yield is not None:
            metric_parts.append(f"当前股息率 {div_yield:.2%}")
        if pb is not None:
            pb_pct_text = f"（10年分位 {pb_pct:.1%}）" if pb_pct is not None else ""
            metric_parts.append(f"PB {pb:.2f}{pb_pct_text}")
        if pe is not None:
            pe_pct_text = f"（10年分位 {pe_pct:.1%}）" if pe_pct is not None else ""
            metric_parts.append(f"PE {pe:.2f}{pe_pct_text}")
        metrics_prefix = "，".join(metric_parts)
        highlight = f"{metrics_prefix}；{profile['moat']}。" if metrics_prefix else f"{profile['moat']}。"

        if profile["tier"] == 1:
            return {
                "tier_name": "🥇 第一梯队（优先进场）",
                "tier_badge": "优先进场",
                "tier_color": "#28a745",
                "badge_bg": "#e6ffed",
                "badge_border": "#b4e6c0",
                "tag": profile["tag"],
                "highlight": highlight,
                "strategy": profile["strategy"],
                "rank": profile["rank"],
            }
        return {
            "tier_name": "🥈 第二梯队（观察配置）",
            "tier_badge": "观察配置",
            "tier_color": "#d97706",
            "badge_bg": "#fff8c5",
            "badge_border": "#f1e05a",
            "tag": profile["tag"],
            "highlight": highlight,
            "strategy": profile["strategy"],
            "rank": profile["rank"],
        }

    dy = div_yield or 0.0
    p_pct = pb_pct if pb_pct is not None else 1.0
    if dy >= 0.06 or (dy >= 0.048 and p_pct <= 0.10):
        return {
            "tier_name": "🥇 第一梯队（优先进场）",
            "tier_badge": "优先进场",
            "tier_color": "#28a745",
            "badge_bg": "#e6ffed",
            "badge_border": "#b4e6c0",
            "tag": "深度价值 · 高确定性",
            "highlight": f"历史估值分位处于历史底部，且股息率达 {dy:.2%}，安全边际极高。",
            "strategy": "建议底仓配置，结合市场节奏逢低吸纳。",
            "rank": 2,
        }
    else:
        return {
            "tier_name": "🥈 第二梯队（观察配置）",
            "tier_badge": "观察配置",
            "tier_color": "#d97706",
            "badge_bg": "#fff8c5",
            "badge_border": "#f1e05a",
            "tag": "稳健观察 · 逢低配置",
            "highlight": f"估值分位达标，股息率 {dy:.2%} 满足门槛，但需留意行业周期波动。",
            "strategy": "建议保持观察，等待更低价格或分步网格轻仓介入。",
            "rank": 6,
        }


def render_email_content(
    config: dict,
    summary: pd.DataFrame,
    candidate_count: int,
    thermometers: Optional[list[IndexThermometer]] = None,
    image_path: Optional[Path] = None,
    pool_warnings: Optional[list[str]] = None,
    run_warnings: Optional[list[str]] = None,
) -> tuple[str, str, str]:
    strategy_cfg = config.get("strategy") or {}
    alerts_cfg = config.get("alerts") or {}

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_date = date.today().strftime("%Y-%m-%d")
    lookback_years = int(alerts_cfg.get("lookback_years", 10))
    dividend_threshold = float(strategy_cfg.get("dividend_yield_threshold", 0.045))
    percentile_threshold = float(alerts_cfg.get("percentile_threshold", 0.20))
    strategy_mode = str(strategy_cfg.get("mode", "strict"))

    candidates = summary[summary["is_watch_candidate"] == True].copy() if not summary.empty else pd.DataFrame()

    text_lines = [
        "【股票池高股息估值观察与进场建议】",
        f"生成时间：{generated_at}",
        f"筛选规则：主指标近 {lookback_years} 年分位 ≤ {percentile_threshold:.0%}，近 410 天已实施分红股息率 ≥ {dividend_threshold:.1%}",
        f"重点观察标的数：{candidate_count} 只",
        "-" * 48,
    ]

    all_warnings, has_pool_warnings = _merge_run_warnings(pool_warnings, run_warnings)
    pool_warnings_html = ""
    if all_warnings:
        warn_title = (
            f"本轮运行警告（含股票池校验提醒，共 {len(all_warnings)} 条）"
            if has_pool_warnings
            else f"本轮运行警告（共 {len(all_warnings)} 条）"
        )
        text_lines.append(f"⚠️【{warn_title}】")
        for w in all_warnings:
            text_lines.append(f"   • {w}")
        text_lines.append("-" * 48)
        items_html = "".join(f"<li>{html_lib.escape(w)}</li>" for w in all_warnings)
        pool_warnings_html = f"""
        <div style="background: #fff8c5; border: 1px solid #d4a72c; border-radius: 6px; padding: 10px 12px; margin-bottom: 14px; font-size: 12px; color: #7a4f01; line-height: 1.6;">
          <b>⚠️ {warn_title}：</b>
          <ul style="margin: 4px 0 0 18px; padding: 0;">{items_html}</ul>
        </div>
        """

    if thermometers:
        text_lines.append("🌡️【大盘与红利整体水温计】")
        for t in thermometers:
            temp_s = f"{t.temperature:.1f}℃" if t.temperature is not None else "暂缺"
            pe_s = f"{t.pe_ttm:.2f}" if t.pe_ttm is not None else "—"
            pct_s = f"{t.pe_percentile:.1%}" if t.pe_percentile is not None else "—"
            div_s = f" ｜ 股息率: {t.dividend_yield:.2%}" if t.dividend_yield is not None else ""
            date_s = f" ｜ 数据日: {t.data_date}" if t.data_date else ""
            cache_parts = []
            if t.pe_is_cached and t.pe_updated_at:
                cache_parts.append(f"PE缓存于 {t.pe_updated_at}")
            if t.div_is_cached and t.div_updated_at:
                cache_parts.append(f"股息率缓存于 {t.div_updated_at}")
            if not cache_parts and t.is_cached and t.updated_at:
                cache_parts.append(f"缓存于 {t.updated_at}")
            cache_s = f" ({'; '.join(cache_parts)})" if cache_parts else ""
            text_lines.append(f"   • {t.index_name}({t.index_code}): 水温 {temp_s} 【{t.status_badge}】 (PE: {pe_s}, 近{lookback_years}年分位: {pct_s}{div_s}{date_s}){cache_s}")
            text_lines.append(f"     指导建议: {t.guidance}")
        text_lines.append("-" * 48)

    thermometers_html = ""
    if thermometers:
        cards_html = []
        for t in thermometers:
            temp_val_str = f"{t.temperature:.1f}℃" if t.temperature is not None else "暂缺"
            pe_val_str = f"{t.pe_ttm:.2f}" if t.pe_ttm is not None else "—"
            pct_val_str = f"{t.pe_percentile:.1%}" if t.pe_percentile is not None else "—"
            div_val_str = f"{t.dividend_yield:.2%}" if t.dividend_yield is not None else "—"
            date_note_html = (
                f"<span style='font-size: 11px; color: #64748b; margin-left: 6px;'>数据日: {html_lib.escape(t.data_date)}</span>"
                if t.data_date
                else ""
            )
            cache_parts = []
            if t.pe_is_cached:
                cache_parts.append(f"PE缓存({t.pe_updated_at or '未知时间'})")
            if t.div_is_cached:
                cache_parts.append(f"股息率缓存({t.div_updated_at or '未知时间'})")
            cache_note_html = (
                f"<div style='font-size: 11px; color: #9a6700; margin-bottom: 4px;'>⚠️ {' ｜ '.join(html_lib.escape(x) for x in cache_parts)}</div>"
                if cache_parts
                else ""
            )
            cards_html.append(f"""
            <div style="flex: 1; min-width: 240px; background: #ffffff; border: 1px solid #e1e4e8; border-radius: 6px; padding: 12px 14px; box-shadow: 0 1px 2px rgba(0,0,0,0.03);">
              <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                <span style="font-size: 15px; font-weight: bold; color: #1a1a1a;">{html_lib.escape(t.index_name)} <span style="font-size: 12px; color: #586069; font-weight: normal;">({html_lib.escape(t.index_code)})</span></span>
                <span style="background: {t.status_bg}; color: {t.status_color}; border: 1px solid {t.status_color}33; padding: 2px 8px; border-radius: 12px; font-size: 12px; font-weight: 600;">{html_lib.escape(t.status_badge)}</span>
              </div>
              {cache_note_html}
              <div style="display: flex; align-items: baseline; gap: 8px; margin-bottom: 4px;">
                <span style="font-size: 22px; font-weight: bold; color: {t.status_color};">{temp_val_str}</span>
                <span style="font-size: 13px; color: #586069;">PE: <b>{pe_val_str}</b> (近{lookback_years}年分位 <b>{pct_val_str}</b>)</span>
              </div>
              <div style="font-size: 13px; color: #444; margin-bottom: 6px;">
                指数股息率：<b style="color: #28a745;">{div_val_str}</b>{date_note_html}
              </div>
              <div style="font-size: 12px; color: #586069; line-height: 1.5; border-top: 1px dashed #e1e4e8; padding-top: 6px;">
                🧭 <b>配置建议</b>：{html_lib.escape(t.guidance)}
              </div>
            </div>
            """)
        thermometers_html = f"""
        <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin-bottom: 16px;">
          <div style="font-size: 14px; font-weight: bold; color: #1e293b; margin-bottom: 10px; display: flex; align-items: center; justify-content: space-between;">
            <span>🌡️ 大盘与红利整体水温计</span>
            <span style="font-size: 12px; color: #64748b; font-weight: normal;">水温越低估值越便宜，胜率越高</span>
          </div>
          <div style="display: flex; gap: 10px; flex-wrap: wrap;">
            {''.join(cards_html)}
          </div>
        </div>
        """

    html_cards = []
    if candidates.empty:
        text_lines.append("本次暂无标的进入重点观察区间。")
        html_cards.append("<p style='color: #666; font-size: 15px;'>本次暂无标的进入重点观察区间。</p>")
    else:
        # 对标的按照梯队优先级排序
        enriched_list = []
        for _, row in candidates.iterrows():
            code = str(row.get("symbol_code", ""))
            name = str(row.get("display_name", ""))
            pb_val = safe_float(row.get("pb"))
            pb_pct_val = safe_float(row.get("pb_10y_percentile"))
            pe_val = safe_float(row.get("pe_ttm"))
            pe_pct_val = safe_float(row.get("pe_ttm_10y_percentile"))
            div_val = safe_float(row.get("dividend_yield"))
            entry_info = get_entry_analysis(code, name, pb_val, pb_pct_val, pe_val, pe_pct_val, div_val)
            enriched_list.append((entry_info["rank"], row, entry_info))

        enriched_list.sort(key=lambda x: x[0])

        for idx, (_, row, entry_info) in enumerate(enriched_list, 1):
            name = str(row.get("display_name", ""))
            code = str(row.get("symbol_code", ""))
            price_val = safe_float(row.get("current_price"))
            price = f"{price_val:.2f} 元" if price_val is not None else "无"
            div_val = safe_float(row.get("dividend_yield"))
            div_yield = f"{div_val:.2%}" if div_val is not None else "无"
            div_ttm_val = safe_float(row.get("dividend_ttm"))
            div_ttm = f"{div_ttm_val:.2f} 元" if div_ttm_val is not None else "无"
            div_hist_desc = str(row.get("dividend_hist_desc", ""))

            pb_val = safe_float(row.get("pb"))
            pb = f"{pb_val:.2f}" if pb_val is not None else "无"
            pb_pct_val = safe_float(row.get("pb_10y_percentile"))
            pb_pct = f"{pb_pct_val:.2%}" if pb_pct_val is not None else "无"

            pe_val = safe_float(row.get("pe_ttm"))
            pe = f"{pe_val:.2f}" if pe_val is not None else "无"
            pe_pct_val = safe_float(row.get("pe_ttm_10y_percentile"))
            pe_pct = f"{pe_pct_val:.2%}" if pe_pct_val is not None else "无"

            primary_ind = str(row.get("primary_indicator", "PB"))
            target_val = safe_float(row.get("target_entry_price"))
            target_str = f"{target_val:.2f} 元" if target_val is not None else "待测算"
            data_status_str = str(row.get("data_status", "正常") or "正常")
            price_date_str = str(row.get("price_trade_date", "") or "")
            val_date_str = str(row.get("latest_trade_date", "") or "")
            status_alert_text = f"\n   • 数据状态：{data_status_str}（现价:{price_date_str} / 估值:{val_date_str}）" if data_status_str != "正常" else ""
            status_alert_html = (
                f"<div style='background: #fff8c5; color: #9a6700; border: 1px solid #f1e05a; padding: 4px 8px; border-radius: 4px; font-size: 12px; margin-bottom: 8px;'>"
                f"ℹ️ 数据状态：{html_lib.escape(data_status_str)}（现价:{html_lib.escape(price_date_str)} / 估值:{html_lib.escape(val_date_str)}）</div>"
                if data_status_str != "正常"
                else ""
            )

            # 分红排雷与质量评估
            consec_val = row.get("consecutive_dividend_years")
            consec_str = f"连续 {int(consec_val)} 年分红" if consec_val is not None and pd.notna(consec_val) and int(consec_val) > 0 else "分红记录偏短"
            payout_desc = str(row.get("dividend_payout_desc", "待测算"))
            quality_label = str(row.get("dividend_quality_label", "⚪ 分红数据不足（待核实）"))
            is_trap = bool(row.get("is_dividend_trap", False))

            trap_alert_text = "\n   • ⚠️【股息陷阱警报】：支付率超 100%，净利润无法覆盖分红，谨防本金亏损！" if is_trap else ""
            trap_alert_html = """
              <div style="background: #ffeef0; color: #cb2431; border: 1px solid #fdaeb7; padding: 6px 10px; border-radius: 4px; font-size: 13px; font-weight: 600; margin-bottom: 8px;">
                ⚠️ 股息陷阱警报：该标的股利支付率超过 100%，净利润无法覆盖分红，需谨防分红不可持续及本金损失风险！
              </div>
            """ if is_trap else ""

            text_lines.append(f"{idx}. {name} ({code}) 【{entry_info['tier_badge']}】")
            text_lines.append(f"   • 标签：{entry_info['tag']}")
            text_lines.append(f"   • 当前价格：{price}（{price_date_str or '日期未知'}） ｜ 现价已低于双达标临界价 {target_str}（勿追高 ✅）")
            if primary_ind.startswith("PB"):
                text_lines.append(f"   • 市净率 PB：{pb}（近{lookback_years}年分位: {pb_pct}，估值日:{val_date_str or '未知'}）")
            else:
                text_lines.append(f"   • 市盈率 PE：{pe}（近{lookback_years}年分位: {pe_pct}，估值日:{val_date_str or '未知'}）")
            text_lines.append(f"   • 当前股息率：{div_yield}（{div_hist_desc} ｜ 近410天已实施分红: {div_ttm}）")
            text_lines.append(f"   • 分红排雷：{quality_label}（{consec_str} ｜ 支付率: {payout_desc}）{trap_alert_text}{status_alert_text}")
            text_lines.append(f"   • 核心看点：{entry_info['highlight']}")
            text_lines.append(f"   • 进场建议：{entry_info['strategy']}")
            text_lines.append("")

            html_cards.append(f"""
            <div style="background: #ffffff; border: 1px solid #e1e4e8; border-radius: 8px; padding: 16px; margin-bottom: 14px; box-shadow: 0 1px 3px rgba(0,0,0,0.04);">
              <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #f0f0f0; padding-bottom: 8px; margin-bottom: 10px;">
                <span style="font-size: 17px; font-weight: bold; color: #1a1a1a;">
                  {idx}. {html_lib.escape(name)} <span style="font-size: 13px; color: #586069; font-weight: normal;">({html_lib.escape(code)})</span>
                </span>
                <span style="background: {entry_info['badge_bg']}; color: {entry_info['tier_color']}; border: 1px solid {entry_info['badge_border']}; padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 600;">
                  {html_lib.escape(entry_info['tier_badge'])}
                </span>
              </div>
              {trap_alert_html}
              {status_alert_html}
              <div style="margin-bottom: 8px; font-size: 13px; color: #0366d6; font-weight: 500;">
                🏷️ <b>策略标签</b>：{html_lib.escape(entry_info['tag'])}
              </div>
              <table style="width: 100%; border-collapse: collapse; font-size: 14px; line-height: 1.8; color: #333333;">
                <tr><td style="width: 112px; color: #666; padding: 2px 0;">当前价格：</td><td><b style="color: #d73a49; font-size: 15px;">{price}</b> <span style="color: #586069; font-size: 11px;">(交易日:{html_lib.escape(price_date_str or '未知')})</span></td></tr>
                <tr><td style="color: #666; padding: 2px 0;">🎯 临界参考价：</td><td><b style="color: #0366d6;">{target_str}</b> <span style="color: #28a745; font-size: 12px; font-weight: bold;">(现价已低于双达标临界价 {target_str}，勿追高 ✅)</span></td></tr>
                <tr><td style="color: #666; padding: 2px 0;">市净率 PB：</td><td><b>{pb}</b>（近 {lookback_years} 年分位：<b style="color: #0366d6;">{pb_pct}</b>）</td></tr>
                <tr><td style="color: #666; padding: 2px 0;">滚动市盈率 PE：</td><td><b>{pe}</b>（近 {lookback_years} 年分位：{pe_pct}）</td></tr>
                <tr><td style="color: #666; padding: 2px 0;">当前股息率：</td><td><b style="color: #28a745; font-size: 15px;">{div_yield}</b> <span style="color: #0366d6; font-size: 12px; font-weight: 500;">({html_lib.escape(div_hist_desc)})</span> <span style="color: #586069; font-size: 12px;">（近410天分红：{div_ttm}）</span></td></tr>
                <tr><td style="color: #666; padding: 2px 0;">🛡️ 分红排雷：</td><td><b style="color: {'#cb2431' if is_trap else '#28a745'};">{html_lib.escape(quality_label)}</b> <span style="color: #586069; font-size: 12px;">（{html_lib.escape(consec_str)} ｜ 支付率：{html_lib.escape(payout_desc)}）</span></td></tr>
              </table>
              <div style="margin-top: 8px; padding: 8px 10px; background: #f6f8fa; border-radius: 4px; font-size: 13px; line-height: 1.6; color: #444;">
                <div style="margin-bottom: 4px;">🌟 <b>核心看点</b>：{html_lib.escape(entry_info['highlight'])}</div>
                <div>📌 <b>进场建议</b>：<span style="color: #b05000; font-weight: 500;">{html_lib.escape(entry_info['strategy'])}</span></div>
              </div>
            </div>
            """)

        text_lines.append("=" * 48)
        text_lines.append("💡 实操进场策略指南：")
        text_lines.append("1. 第一梯队（优先进场）：确定性与安全垫极高，适合作为核心底仓分批买入。")
        text_lines.append("2. 第二梯队（观察配置）：受行业周期波动影响稍大，适合作为类固收或周期博弈品种逢低网格挂单。")
        text_lines.append("3. 建仓节奏：建议采取「底仓 3~4 成 + 逢跌分批网格」策略，拒绝追高。")

    # 构建未达标标的的“备战清单”与目标进场价
    pending = summary[summary["is_watch_candidate"] == False].copy() if not summary.empty else pd.DataFrame()
    pending_html_section = ""
    if not pending.empty:
        if "price_gap_pct" in pending.columns:
            pending = pending.sort_values(by="price_gap_pct", ascending=False, na_position="last")

        text_lines.append("")
        text_lines.append("-" * 48)
        text_lines.append("🎯【潜在标的备战清单（挂单与买入点测算）】")
        text_lines.append("（按距离目标价由近及远排列，可在券商 App 提前设置条件单）")
        text_lines.append("")

        pending_rows = []
        for p_idx, (_, p_row) in enumerate(pending.iterrows(), 1):
            p_name = str(p_row.get("display_name", ""))
            p_code = str(p_row.get("symbol_code", ""))
            p_price = safe_float(p_row.get("current_price"))
            p_target = safe_float(p_row.get("target_entry_price"))
            p_gap = safe_float(p_row.get("price_gap_pct"))
            p_bottle = str(p_row.get("bottleneck_reason", ""))

            p_price_str = f"{p_price:.2f} 元" if p_price is not None else "无"
            p_basis = str(p_row.get("target_price_basis", "") or "")
            if p_target is not None:
                p_basis_note = f"（{p_basis}）" if "仅按" in p_basis else ""
                p_target_str = f"≤ {p_target:.2f} 元{p_basis_note}"
            else:
                p_target_str = "待测算"

            p_consec_val = p_row.get("consecutive_dividend_years")
            p_consec_str = f"连续 {int(p_consec_val)} 年" if p_consec_val is not None and pd.notna(p_consec_val) and int(p_consec_val) > 0 else "记录偏短"
            p_payout_val = safe_float(p_row.get("dividend_payout_ratio"))
            p_payout_str = format_percent(p_payout_val) if p_payout_val is not None else "待测"
            p_payout_desc = str(p_row.get("dividend_payout_desc", "待测算"))
            p_div_hist = str(p_row.get("dividend_hist_desc", ""))

            if p_gap is not None:
                p_gap_str = f"{p_gap:.1%}"
                if p_gap >= -0.06:
                    p_badge = "🔔 即将达标"
                    p_color = "#b05000"
                    p_bg = "#fff8c5"
                elif p_gap >= -0.15:
                    p_badge = "⏳ 密切关注"
                    p_color = "#0366d6"
                    p_bg = "#f1f8ff"
                else:
                    p_badge = "🧘 耐心等待"
                    p_color = "#586069"
                    p_bg = "#f6f8fa"
            else:
                p_gap_str = "无"
                p_badge = "观察中"
                p_color = "#586069"
                p_bg = "#f6f8fa"

            text_lines.append(f"{p_idx}. {p_name} ({p_code}) 【{p_badge}】")
            text_lines.append(f"   • 当前现价：{p_price_str} ｜ 目标买入价：{p_target_str}（还需 {p_gap_str}）")
            text_lines.append(f"   • 分红质量：{p_consec_str}分红 ｜ 支付率: {p_payout_desc} ｜ {p_div_hist}")
            text_lines.append(f"   • 观察瓶颈：{p_bottle}")
            text_lines.append("")

            pending_rows.append(f"""
            <tr style="border-bottom: 1px solid #f0f0f0; font-size: 13px;">
              <td style="padding: 9px 6px; font-weight: bold; color: #1a1a1a;">
                {html_lib.escape(p_name)} <span style="font-size: 11px; color: #666; font-weight: normal;">({html_lib.escape(p_code)})</span>
              </td>
              <td style="padding: 9px 6px; color: #444;">{p_price_str}</td>
              <td style="padding: 9px 6px; font-weight: bold; color: #0366d6;">{p_target_str}</td>
              <td style="padding: 9px 6px;">
                <span style="background: {p_bg}; color: {p_color}; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: bold;">
                  还需 {p_gap_str}
                </span>
              </td>
              <td style="padding: 9px 6px; color: #444; font-size: 12px;">
                <span>{html_lib.escape(p_consec_str)}</span><br/>
                <span style="color: #666; font-size: 11px;">支付率 {html_lib.escape(p_payout_str)}</span><br/>
                <span style="color: #0366d6; font-size: 11px;">{html_lib.escape(p_div_hist)}</span>
              </td>
              <td style="padding: 9px 6px; color: #586069; font-size: 12px;">{html_lib.escape(p_bottle)}</td>
            </tr>
            """)

        pending_html_section = f"""
        <div style="margin-top: 24px; padding-top: 16px; border-top: 2px dashed #e1e4e8;">
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px;">
            <h3 style="margin: 0; font-size: 16px; color: #1a1a1a;">🎯 潜在标的备战清单（挂单与买入点测算）</h3>
            <span style="font-size: 12px; color: #586069;">按距离目标价由近及远排列</span>
          </div>
          <div style="background: #f6f8fa; border: 1px solid #e1e4e8; border-radius: 6px; padding: 8px 12px; margin-bottom: 12px; font-size: 12px; color: #586069;">
            💡 提示：以下标的当前尚未达标，已为你倒算出触发买入信号的<b>精确击球价格</b>，可在券商 App 提前设置条件单挂单等跌。
          </div>
          <div style="overflow-x: auto;">
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
              <thead>
                <tr style="background: #f1f3f5; color: #495057; text-align: left; font-size: 12px;">
                  <th style="padding: 8px 6px;">标的名称</th>
                  <th style="padding: 8px 6px;">当前现价</th>
                  <th style="padding: 8px 6px;">目标买入价</th>
                  <th style="padding: 8px 6px;">距目标价</th>
                  <th style="padding: 8px 6px;">分红质量与历史分位</th>
                  <th style="padding: 8px 6px;">主要观察瓶颈</th>
                </tr>
              </thead>
              <tbody>
                {''.join(pending_rows)}
              </tbody>
            </table>
          </div>
        </div>
        """

    text_body = "\n".join(text_lines)
    html_body_card = f"""
    <html>
      <head><meta charset="utf-8"/></head>
      <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f6f8fa; padding: 20px 10px; color: #24292e;">
        <div style="max-width: 600px; margin: 0 auto;">
          <div style="background: #24292e; color: #ffffff; padding: 16px 20px; border-radius: 8px 8px 0 0;">
            <h2 style="margin: 0; font-size: 19px; letter-spacing: 0.5px;">📈 股票池高股息估值观察与进场建议</h2>
            <div style="font-size: 13px; color: #959da5; margin-top: 6px;">生成时间：{generated_at} ｜ 模式：{html_lib.escape(strategy_mode)} ｜ 重点标的：{candidate_count} 只</div>
          </div>
          <div style="background: #ffffff; border: 1px solid #e1e4e8; border-top: none; border-radius: 0 0 8px 8px; padding: 18px;">
            <div style="background: #f1f8ff; border-left: 4px solid #0366d6; padding: 8px 12px; font-size: 13px; color: #0366d6; margin-bottom: 16px; border-radius: 0 4px 4px 0;">
              筛选规则：主指标近 {lookback_years} 年分位 ≤ {percentile_threshold:.0%}，且近 410 天已实施分红股息率 ≥ {dividend_threshold:.1%}
            </div>
            {pool_warnings_html}
            {thermometers_html}
            {''.join(html_cards)}
            <div style="background: #fdf6ec; border-left: 4px solid #e6a23c; padding: 12px 14px; margin-top: 20px; border-radius: 0 4px 4px 0; font-size: 13px; line-height: 1.8; color: #5c3c00;">
              <b>💡 实操进场策略指南：</b><br/>
              • <b>第一梯队（优先进场）</b>：现金流与分红确定性极高，具备坚实安全垫，适合作为核心底仓分批买入。<br/>
              • <b>第二梯队（观察配置）</b>：受宏观或行业周期影响稍大，适合作为类固收或周期博弈品种，建议逢低网格挂单。<br/>
              • <b>建仓节奏</b>：建议采取「底仓 3~4 成 + 逢跌分批网格」策略，拒绝追高，跌出来的才是真机会。<br/>
              • <b>挂单备战</b>：参考下方【备战清单】的目标价在券商设置“到价提醒”或“网格买入条件单”。
            </div>
            {pending_html_section}
          </div>
        </div>
      </body>
    </html>
    """

    email_html = html_body_card
    if image_path and image_path.exists():
        text_lines.append("")
        text_lines.append("📎【附件提醒】：已随信附送《高股息估值观察高清长图》，可在邮件附件中查阅或长按保存。")
        text_body = "\n".join(text_lines)

        image_preview_section = """
            <div style="margin-top: 24px; padding-top: 16px; border-top: 2px dashed #e1e4e8; text-align: center;">
              <div style="font-size: 14px; font-weight: bold; color: #1a1a1a; margin-bottom: 6px;">📱 高清手机长图（长按图片可保存至相册 / 转发分享）</div>
              <div style="font-size: 12px; color: #586069; margin-bottom: 12px;">已同步生成高清手机长图并作为邮件附件，方便在手机相册或微信中随时查阅</div>
              <img src="cid:valuation_card_image" style="max-width: 100%; border-radius: 8px; box-shadow: 0 2px 10px rgba(0,0,0,0.08); border: 1px solid #e1e4e8;" alt="高股息估值观察长图" />
            </div>
        """
        email_html = html_body_card.replace(
            "</div>\n        </div>\n      </body>",
            f"{image_preview_section}\n          </div>\n        </div>\n      </body>",
        )

    return email_html, text_body, report_date


def build_email_message(
    config: dict,
    summary: pd.DataFrame,
    candidate_count: int,
    thermometers: Optional[list[IndexThermometer]] = None,
    image_path: Optional[Path] = None,
    pool_warnings: Optional[list[str]] = None,
    run_warnings: Optional[list[str]] = None,
) -> EmailMessage:
    email_cfg = config.get("email") or {}
    required_keys = ["smtp_host", "smtp_port", "username", "password", "from_addr", "to_addrs"]
    missing = [key for key in required_keys if not email_cfg.get(key)]
    if missing:
        raise ConfigError(f"Missing email config keys: {', '.join(missing)}")

    email_html, text_body, report_date = render_email_content(
        config,
        summary,
        candidate_count,
        thermometers=thermometers,
        image_path=image_path,
        pool_warnings=pool_warnings,
        run_warnings=run_warnings,
    )

    message = EmailMessage()
    message["Subject"] = f"【股票估值与进场建议】{report_date} 共 {candidate_count} 只标的进入观察区间"
    message["From"] = email_cfg["from_addr"]
    message["To"] = ", ".join(email_cfg["to_addrs"])
    message.set_content(text_body)
    message.add_alternative(email_html, subtype="html")

    if image_path and image_path.exists():
        img_data = image_path.read_bytes()
        # 1. 关联至 HTML 内嵌显示
        message.get_payload()[-1].add_related(
            img_data,
            maintype="image",
            subtype="png",
            cid="<valuation_card_image>",
            filename=f"高股息估值观察长图_{report_date}.png",
            disposition="inline",
        )
        # 2. 同时作为独立附件提供，方便一键保存至相册
        message.add_attachment(
            img_data,
            maintype="image",
            subtype="png",
            filename=f"高股息估值观察长图_{report_date}.png",
        )

    return message


def generate_long_image_with_reason(html_content: str, output_path: Path) -> tuple[Optional[Path], Optional[str]]:
    """
    使用 Playwright 将 HTML 内容渲染并导出为高清晰度移动端长图 (Retina 2x)。
    返回: (输出路径或 None, 失败原因或 None，不含堆栈)。
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        msg = "未安装 playwright 依赖包"
        logger.warning("Could not generate long image: %s", msg)
        return None, msg

    try:
        with sync_playwright() as p:
            browser = None
            for channel in (None, "msedge", "chrome"):
                try:
                    browser = p.chromium.launch(channel=channel) if channel else p.chromium.launch()
                    break
                except Exception:
                    continue
            if browser is None:
                msg = "未检测到可用的 Chromium/Edge/Chrome 浏览器（可运行 python -m playwright install chromium，或在配置中设置 report.generate_long_image: false）"
                logger.warning("Could not generate long image via Playwright: %s", msg)
                return None, msg
            # 640px 手机卡片标准宽度，Retina 2x 缩放，保证手机端极度清晰
            page = browser.new_page(viewport={"width": 640, "height": 800}, device_scale_factor=2)
            page.set_content(html_content, wait_until="networkidle")
            page.screenshot(path=str(output_path), full_page=True)
            browser.close()
        logger.info("Successfully generated mobile long image at %s", output_path)
        return output_path, None
    except Exception as exc:
        brief = str(exc).splitlines()[0][:120] if str(exc) else exc.__class__.__name__
        logger.warning("Could not generate long image via Playwright: %s", brief)
        return None, f"Playwright 渲染失败（{brief}）"


def generate_long_image(html_content: str, output_path: Path) -> Optional[Path]:
    path, _reason = generate_long_image_with_reason(html_content, output_path)
    return path


def send_email(
    config: dict,
    summary: pd.DataFrame,
    candidate_count: int,
    thermometers: Optional[list[IndexThermometer]] = None,
    image_path: Optional[Path] = None,
    pool_warnings: Optional[list[str]] = None,
    run_warnings: Optional[list[str]] = None,
) -> None:
    message = build_email_message(
        config,
        summary,
        candidate_count,
        thermometers=thermometers,
        image_path=image_path,
        pool_warnings=pool_warnings,
        run_warnings=run_warnings,
    )
    email_cfg = config["email"]
    timeout_sec = int(email_cfg.get("timeout_seconds", DEFAULT_SMTP_TIMEOUT_SECONDS))

    if email_cfg.get("use_ssl", True):
        with smtplib.SMTP_SSL(email_cfg["smtp_host"], int(email_cfg["smtp_port"]), timeout=timeout_sec) as smtp:
            smtp.login(email_cfg["username"], email_cfg["password"])
            smtp.send_message(message)
    else:
        with smtplib.SMTP(email_cfg["smtp_host"], int(email_cfg["smtp_port"]), timeout=timeout_sec) as smtp:
            smtp.starttls()
            smtp.login(email_cfg["username"], email_cfg["password"])
            smtp.send_message(message)


def resolve_cli_path(raw: str) -> Path:
    path = Path(raw)
    if path.exists() or path.is_absolute():
        return path
    script_relative = Path(__file__).resolve().parent / path
    if script_relative.exists():
        return script_relative
    return path


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    parser = argparse.ArgumentParser(description="Monitor PE/PB percentiles and dividends for stocks in stocks.txt")
    parser.add_argument("--config", default="monitor_config.yaml", help="Path to YAML config")
    parser.add_argument("--pool", default="stocks.txt", help="Path to stock pool file")
    parser.add_argument("--skip-email", action="store_true", help="Generate reports without sending email")
    parser.add_argument("--force-email", action="store_true", help="Bypass same-round idempotency guard and send email")
    args = parser.parse_args()

    config_path = resolve_cli_path(args.config)
    pool_path = resolve_cli_path(args.pool)
    config = load_config(config_path)
    validate_config(config, skip_email=args.skip_email)
    ensure_directories(config)

    data_dir = Path(config["paths"]["data_dir"])
    output_dir = Path(config["paths"]["output_dir"])
    db_path = data_dir / "valuation_cache.sqlite3"
    lock_path = data_dir / "monitor.lock"
    email_state_path = data_dir / "email_state.json"
    threshold = float(config["alerts"].get("percentile_threshold", 0.2))
    lookback_years = int(config["alerts"].get("lookback_years", 10))
    strategy_cfg = config.get("strategy") or {}
    dividend_threshold = float(strategy_cfg.get("dividend_yield_threshold", 0.045))
    strategy_mode = str(strategy_cfg.get("mode", "strict")).strip().lower() or "strict"
    report_cfg = config.get("report") or {}
    generate_long_image_enabled = bool(report_cfg.get("generate_long_image", True))

    try:
        with RunLock(lock_path):
            conn = connect_db(db_path)
            try:
                run_warnings: list[str] = []
                pool_rows = load_stock_pool(pool_path)
                raw_stock_basic = fetch_stock_basic()
                (
                    stock_basic,
                    fallback_name_map,
                    fallback_source_label,
                    fallback_source_note,
                    prefetched_industries,
                    name_source_warnings,
                ) = resolve_name_verification_source(conn, pool_rows, raw_stock_basic)
                run_warnings.extend(name_source_warnings)
                symbols, pool_warnings = resolve_symbols(
                    pool_rows,
                    stock_basic,
                    fallback_name_map=fallback_name_map,
                    fallback_source_label=fallback_source_label,
                    fallback_source_note=fallback_source_note,
                )
                if not symbols:
                    warnings_text = "\n".join(f"- {w}" for w in pool_warnings)
                    raise RuntimeError(f"No valid symbols resolved from stock pool:\n{warnings_text}")

                upsert_symbols(conn, symbols)
                for symbol in symbols:
                    row_count = sync_symbol_history(
                        conn, symbol.symbol_code, lookback_years=lookback_years, warnings_out=run_warnings
                    )
                    if row_count == 0:
                        logger.warning("No valuation history saved for %s", symbol.symbol_code)

                summary = build_summary(
                    conn,
                    symbols,
                    lookback_years,
                    threshold,
                    dividend_threshold,
                    strategy_mode,
                    warnings_out=run_warnings,
                    prefetched_industries=prefetched_industries if prefetched_industries else None,
                )
                thermometers = fetch_market_thermometers(conn, warnings_out=run_warnings)
                candidate_rows = summary[summary["is_watch_candidate"] == True] if not summary.empty else pd.DataFrame()
                candidate_count = int(len(candidate_rows))
                candidate_codes = candidate_rows["symbol_code"].astype(str).tolist() if not candidate_rows.empty else []

                # 生成与导出移动端卡片 HTML 及（可选）高清长图（先清理旧图，防止本次失败残留）
                card_image_path = output_dir / "valuation_card.png"
                card_html_path = output_dir / "valuation_card.html"
                if card_image_path.exists():
                    try:
                        card_image_path.unlink()
                    except OSError as exc:
                        logger.warning("Could not remove stale card image %s: %s", card_image_path, exc)

                long_image_file = None
                try:
                    card_html, _, _ = render_email_content(
                        config,
                        summary,
                        candidate_count,
                        thermometers=thermometers,
                        image_path=None,
                        pool_warnings=pool_warnings,
                        run_warnings=run_warnings,
                    )
                    if generate_long_image_enabled:
                        long_image_file, img_err = generate_long_image_with_reason(card_html, card_image_path)
                        if long_image_file is None and img_err:
                            run_warnings.append(f"长图未生成：{img_err}（HTML 报表与邮件正文不受影响，仅缺长图附件）")
                            # 补充长图失败警告后重新渲染卡片 HTML，确保所有产物警告区一致
                            card_html, _, _ = render_email_content(
                                config,
                                summary,
                                candidate_count,
                                thermometers=thermometers,
                                image_path=None,
                                pool_warnings=pool_warnings,
                                run_warnings=run_warnings,
                            )
                    card_html_path.write_text(card_html, encoding="utf-8")
                except Exception as exc:
                    brief = str(exc).splitlines()[0][:120] if str(exc) else exc.__class__.__name__
                    logger.warning("Failed to prepare card HTML or long image: %s", exc)
                    run_warnings.append(f"卡片/长图生成异常：{brief}")

                csv_path, html_path, alerts_path = save_reports(
                    summary,
                    output_dir,
                    threshold,
                    dividend_threshold,
                    strategy_mode,
                    lookback_years=lookback_years,
                    pool_warnings=pool_warnings,
                    run_warnings=run_warnings,
                )

                email_enabled = bool((config.get("email") or {}).get("enabled", False))
                should_send = email_enabled and (not args.skip_email)
                email_skipped_reason = None
                email_error = None
                report_date = date.today().strftime("%Y-%m-%d")
                fingerprint = compute_email_fingerprint(report_date, candidate_codes, strategy_mode)

                if should_send:
                    state = load_email_state(email_state_path)
                    skip_now, skip_reason = should_skip_email_for_state(state, fingerprint, force_email=args.force_email)
                    if skip_now:
                        email_skipped_reason = skip_reason
                        should_send = False
                    else:
                        state = mark_email_pending(
                            email_state_path, state, fingerprint, report_date, strategy_mode, candidate_codes
                        )
                        try:
                            send_email(
                                config,
                                summary,
                                candidate_count,
                                thermometers=thermometers,
                                image_path=long_image_file,
                                pool_warnings=pool_warnings,
                                run_warnings=run_warnings,
                            )
                            mark_email_sent(
                                email_state_path, state, fingerprint, report_date, strategy_mode, candidate_codes
                            )
                        except Exception as exc:
                            email_error = exc
                            mark_email_failed(email_state_path, state, fingerprint, str(exc))

                all_warnings, _ = _merge_run_warnings(pool_warnings, run_warnings)
                print(f"Saved CSV: {csv_path}")
                print(f"Saved HTML: {html_path}")
                print(f"Saved alerts: {alerts_path}")
                if card_html_path.exists():
                    print(f"Saved Card HTML: {card_html_path}")
                if long_image_file and long_image_file.exists():
                    print(f"Saved Long Image: {long_image_file}")
                elif not generate_long_image_enabled:
                    print("Long Image: skipped (report.generate_long_image=false)")
                if all_warnings:
                    print(f"Run Warnings ({len(all_warnings)}):")
                    for w in all_warnings:
                        print(f"  - {w}")
                print(f"Strategy mode: {strategy_mode}")
                print(f"Dividend threshold: {dividend_threshold:.2%}")
                print(f"Candidates: {candidate_count}")
                if thermometers:
                    print("Market Thermometers:")
                    for t in thermometers:
                        temp_info = f"{t.temperature:.1f}℃" if t.temperature is not None else "暂缺"
                        pe_info = f"{t.pe_ttm:.2f}" if t.pe_ttm is not None else "—"
                        pct_info = f"{t.pe_percentile:.1%}" if t.pe_percentile is not None else "—"
                        div_info = f", 股息率 {t.dividend_yield:.2%}" if t.dividend_yield is not None else ""
                        date_info = f", 数据日 {t.data_date}" if t.data_date else ""
                        cache_parts = []
                        if t.pe_is_cached and t.pe_updated_at:
                            cache_parts.append(f"PE缓存于 {t.pe_updated_at}")
                        if t.div_is_cached and t.div_updated_at:
                            cache_parts.append(f"股息率缓存于 {t.div_updated_at}")
                        cache_info = f" ({'; '.join(cache_parts)})" if cache_parts else ""
                        print(f"  - {t.index_name} ({t.index_code}): {temp_info} [{t.status_badge}] (PE {pe_info}, 分位 {pct_info}{div_info}{date_info}){cache_info}")
                if email_skipped_reason:
                    print(f"Email skipped by idempotency guard ({email_skipped_reason}); use --force-email to override")
                elif should_send and email_error is None:
                    print(f"Email alerts sent for this run with {candidate_count} candidates (fingerprint={fingerprint})")
                elif should_send:
                    print(f"Email alerts failed (reports preserved): {email_error}")
                    sys.exit(EXIT_EMAIL_FAILED)
                elif not email_enabled:
                    print("Email alerts skipped because email is disabled")
                else:
                    print("Email alerts skipped because --skip-email was provided")
            finally:
                conn.close()
    except LockBusyError as exc:
        print(f"Run aborted: {exc}", file=sys.stderr)
        sys.exit(EXIT_LOCK_BUSY)


if __name__ == "__main__":
    main()
