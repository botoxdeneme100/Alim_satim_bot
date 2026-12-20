import csv
import os
import time
from datetime import datetime, timezone
import requests

# Tüm ağlar (istersen ekleyip çıkarabilirsin)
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


def has_dexscreener_sell_activity(pair: dict) -> bool:
    """
    DEX Screener API'de vergi/honeypot alanı gelmediği için yalnızca
    en azından gerçekleşmiş satış işlemi (txns.sells > 0) olup olmadığına bakar.
    """
    txns = pair.get("txns") or {}
    for window in ("h24", "h6", "h1", "m5"):
        bucket = txns.get(window) or {}
        buys = int(bucket.get("buys") or 0)
        sells = int(bucket.get("sells") or 0)
        if buys > 0 and sells > 0:
            return True
    return False


def load_trades() -> dict[tuple[str, str], dict]:
    """Mevcut trades.csv kayıtlarını korur; (chain_id, token_address) başına 1 kayıt tutar."""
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
                row["chain_id"] = chain_id

            key = (chain_id.lower(), token_addr.lower())
            if key not in trades:
                trades[key] = {col: row.get(col, "") for col in FIELDNAMES}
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
    pairs = (resp.json().get("pairs") or [])
    return [p for p in pairs if p.get("chainId") == chain_id and p.get("priceUsd")]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_once() -> None:
    trades = load_trades()

    for chain_id in CHAINS:
        try:
            pairs = fetch_chain_pairs(chain_id)
        except Exception as exc:
            print(f"[{chain_id}] Liste alınamadı: {exc}")
            continue

        # Aynı turda aynı token için en yüksek likiditeli havuzu seç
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

            # Bu token için daha önce pozisyon açıldıysa 2. pozisyon açma
            if key not in trades:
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
                print(f"[{chain_id}:{symbol}] 1. POZİSYON AÇILDI")
                continue

            row = trades[key]
            row["last_price"] = f"{price:.10f}"
            row["liquidity_usd"] = f"{liquidity:.2f}"

            if row["status"] == "OPEN":
                entry = float(row["entry_price"])
                if price <= entry * SL_RATIO:
                    row["status"] = "CLOSED_SL"
                    row["closed_at"] = now_iso()
                elif price >= entry * TP_RATIO:
                    row["status"] = "CLOSED_TP"
                    row["closed_at"] = now_iso()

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
    main()
