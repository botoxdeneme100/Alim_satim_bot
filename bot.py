import csv
import os
import time
from datetime import datetime, timezone
import requests

CHAINS = [
    "solana",
    "base",
    "ethereum",
    "bsc",
    "arbitrum",
    "polygon",
]

POLL_SECONDS = 30
SL_RATIO = 0.95              # %5 stop-loss
TP_RATIO = 1.50              # %50 take-profit
CSV_FILE = "trades.csv"
MAX_AGE_MS = int(os.getenv("MAX_AGE_SECONDS", "60")) * 1000
MIN_LIQUIDITY_USD = float(os.getenv("MIN_LIQUIDITY_USD", "1000"))

FIELDNAMES = [
    "token_address",
    "chain_id",
    "pair_address",
    "symbol",
    "entry_price",
    "sl_price",
    "tp_price",
    "last_price",
    "liquidity_usd",
    "status",       # OPEN, CLOSED_SL, CLOSED_TP
    "opened_at",
    "closed_at",
]


def is_created_within_window(pair: dict, now_ms: int, max_age_ms: int) -> bool:
    created_at = pair.get("pairCreatedAt")
    if created_at is None:
        return False
    try:
        created_ms = int(created_at)
    except (TypeError, ValueError):
        return False
    age_ms = now_ms - created_ms
    return 0 <= age_ms <= max_age_ms


def has_dexscreener_sell_activity(pair: dict) -> bool:
    txns = pair.get("txns") or {}
    for window in ("m5", "h1", "h6", "h24"):
        bucket = txns.get(window) or {}
        buys = int(bucket.get("buys") or 0)
        sells = int(bucket.get("sells") or 0)
        if buys > 0 and sells > 0:
            return True
    return False


def load_trades() -> dict[tuple[str, str], dict]:
    if not os.path.exists(CSV_FILE):
        return {}

    trades: dict[tuple[str, str], dict] = {}
    with open(CSV_FILE, "r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            token_addr = (row.get("token_address") or "").strip()
            if not token_addr:
                continue

            chain_id = (row.get("chain_id") or "").strip()
            if not chain_id:
                pair_addr = (row.get("pair_address") or "").strip()
                chain_id = "base" if pair_addr.startswith("0x") else "unknown"

            key = (chain_id.lower(), token_addr.lower())
            if key not in trades:
                normalized = {col: row.get(col, "") for col in FIELDNAMES}
                normalized["chain_id"] = chain_id
                trades[key] = normalized
    return trades


def save_trades(trades: dict[tuple[str, str], dict]) -> None:
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(trades.values())


def fetch_chain_pairs(chain_id: str) -> list[dict]:
    url = f"https://api.dexscreener.com/latest/dex/search?q={chain_id}"
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    pairs = resp.json().get("pairs") or []
    return [p for p in pairs if p.get("chainId") == chain_id and p.get("priceUsd")]


def fetch_tokens_latest_pairs(addresses: list[str]) -> list[dict]:
    """Açık pozisyonlar için 30'luk gruplar halinde doğrudan güncel havuz verisi çeker."""
    results: list[dict] = []
    chunk_size = 30
    for i in range(0, len(addresses), chunk_size):
        chunk = addresses[i : i + chunk_size]
        url = f"https://api.dexscreener.com/latest/dex/tokens/{','.join(chunk)}"
        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            pairs = resp.json().get("pairs") or []
            results.extend(pairs)
        except Exception as exc:
            print(f"[OPEN-PRICE] Grup alınamadı: {exc}")
    return results


def refresh_open_positions(trades: dict[tuple[str, str], dict]) -> None:
    open_keys = [k for k, r in trades.items() if r.get("status") == "OPEN"]
    if not open_keys:
        return

    addr_map = {k[1]: trades[k]["token_address"] for k in open_keys}
    pairs = fetch_tokens_latest_pairs(list(addr_map.values()))

    best_by_key: dict[tuple[str, str], dict] = {}
    for pair in pairs:
        if not pair.get("priceUsd"):
            continue
        chain_id = (pair.get("chainId") or "").strip().lower()
        base_token = pair.get("baseToken") or {}
        token_addr = (base_token.get("address") or "").strip().lower()
        key = (chain_id, token_addr)
        if key not in trades or trades[key].get("status") != "OPEN":
            continue

        liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
        prev_liq = float(
            ((best_by_key.get(key) or {}).get("liquidity") or {}).get("usd") or -1.0
        )
        if liq > prev_liq:
            best_by_key[key] = pair

    for key, pair in best_by_key.items():
        row = trades[key]
        price = float(pair["priceUsd"])
        liquidity = float((pair.get("liquidity") or {}).get("usd") or 0.0)

        row["last_price"] = f"{price:.10f}"
        row["liquidity_usd"] = f"{liquidity:.2f}"

        entry = float(row["entry_price"])
        if price <= entry * SL_RATIO:
            row["status"] = "CLOSED_SL"
            row["closed_at"] = now_iso()
            print(f"[{row['chain_id']}:{row['symbol']}] CLOSED_SL")
        elif price >= entry * TP_RATIO:
            row["status"] = "CLOSED_TP"
            row["closed_at"] = now_iso()
            print(f"[{row['chain_id']}:{row['symbol']}] CLOSED_TP")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_once() -> None:
    trades = load_trades()
    now_ms = int(time.time() * 1000)

    # 1. Önce mevcut OPEN pozisyonların fiyatını doğrudan güncelle ve SL/TP kontrol et
    refresh_open_positions(trades)

    # 2. Yeni coin taraması
    for chain_id in CHAINS:
        try:
            pairs = fetch_chain_pairs(chain_id)
        except Exception as exc:
            print(f"[{chain_id}] Liste alınamadı: {exc}")
            continue

        best_by_token: dict[str, dict] = {}
        for pair in pairs:
            base_token = pair.get("baseToken") or {}
            token_addr = (base_token.get("address") or "").strip()
            if not token_addr:
                continue

            key_addr = token_addr.lower()
            liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
            prev_liq = float(
                ((best_by_token.get(key_addr) or {}).get("liquidity") or {}).get("usd") or -1.0
            )
            if liq > prev_liq:
                best_by_token[key_addr] = pair

        for key_addr, pair in best_by_token.items():
            key = (chain_id.lower(), key_addr)
            pair_addr = (pair.get("pairAddress") or "").strip()
            base_token = pair.get("baseToken") or {}
            token_addr = (base_token.get("address") or "").strip()
            symbol = base_token.get("symbol", "UNKNOWN")
            price = float(pair["priceUsd"])
            liquidity = float((pair.get("liquidity") or {}).get("usd") or 0.0)

            if key in trades:
                continue

            if liquidity < MIN_LIQUIDITY_USD:
                continue
            if not is_created_within_window(pair, now_ms, MAX_AGE_MS):
                continue
            if not has_dexscreener_sell_activity(pair):
                print(f"[{chain_id}:{symbol}] ELENDİ (Satış işlemi kaydı yok)")
                continue

            trades[key] = {
                "token_address": token_addr,
                "chain_id": chain_id,
                "pair_address": pair_addr,
                "symbol": symbol,
                "entry_price": f"{price:.10f}",
                "sl_price": f"{price * SL_RATIO:.10f}",
                "tp_price": f"{price * TP_RATIO:.10f}",
                "last_price": f"{price:.10f}",
                "liquidity_usd": f"{liquidity:.2f}",
                "status": "OPEN",
                "opened_at": now_iso(),
                "closed_at": "",
            }
            print(f"[{chain_id}:{symbol}] 1. POZİSYON AÇILDI (son 60sn)")

    save_trades(trades)


def main() -> None:
    if os.getenv("RUN_ONCE", "0") == "1":
        run_once()
        return

    while True:
        try:
            run_once()
            print(f"[{now_iso()}] Güncellendi -> {CSV_FILE}")
        except Exception as exc:
            print(f"[{now_iso()}] Hata: {exc}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
