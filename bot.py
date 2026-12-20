import csv
import os
import time
from datetime import datetime, timezone
import requests

# Ayarlar
CHAIN_ID = "base"            # "base", "bsc", "ethereum", "solana"
POLL_SECONDS = 30
SL_RATIO = 0.95              # %5 stop-loss
TP_RATIO = 1.50              # %50 take-profit
CSV_FILE = "trades.csv"
ENDPOINT = f"https://api.dexscreener.com/latest/dex/search?q={CHAIN_ID}"

# GoPlus EVM zincir ID'leri
GOPLUS_CHAIN_MAP = {
    "ethereum": "1",
    "bsc": "56",
    "polygon": "137",
    "arbitrum": "42161",
    "base": "8453",
}

FIELDNAMES = [
    "pair_address",
    "token_address",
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


def is_safe_token(token_address: str, chain_id: str) -> bool:
    """Alım/satım vergisi %0 ve satım yasağı (honeypot) olmayan tokenleri onaylar."""
    try:
        # Solana için GoPlus Solana endpoint'i
        if chain_id == "solana":
            url = f"https://api.gopluslabs.io/api/v1/solana/token_security?contract_addresses={token_address}"
            resp = requests.get(url, timeout=10)
            data = resp.json().get("result", {}).get(token_address, {})
            if not data:
                return False
            # Solana'da transfer fee (vergi) veya freeze/closable risk kontrolü
            transfer_fee = data.get("transfer_fee", {})
            if transfer_fee and float(transfer_fee.get("current_fee_rate") or 0) > 0:
                return False
            if str(data.get("freezable", {}).get("status")) == "1":
                return False
            return True

        # EVM ağları (Base, BSC, Ethereum vb.) için GoPlus Security API
        gp_chain = GOPLUS_CHAIN_MAP.get(chain_id)
        if not gp_chain:
            return False

        url = f"https://api.gopluslabs.io/api/v1/token_security/{gp_chain}?contract_addresses={token_address}"
        resp = requests.get(url, timeout=10)
        result = resp.json().get("result", {})
        data = result.get(token_address.lower(), {})

        if not data:
            return False

        is_honeypot = str(data.get("is_honeypot", "1")) == "1"
        cannot_sell_all = str(data.get("cannot_sell_all", "0")) == "1"
        buy_tax = float(data.get("buy_tax") or 0)
        sell_tax = float(data.get("sell_tax") or 0)

        if is_honeypot or cannot_sell_all:
            return False
        if buy_tax > 0 or sell_tax > 0:
            return False

        return True
    except Exception:
        # API yanıt vermezse güvenli tarafta kalıp atla
        return False


def load_trades() -> dict[str, dict]:
    if not os.path.exists(CSV_FILE):
        return {}
    trades = {}
    with open(CSV_FILE, "r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            trades[row["pair_address"]] = row
    return trades


def save_trades(trades: dict[str, dict]) -> None:
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(trades.values())


def fetch_pairs() -> list[dict]:
    resp = requests.get(ENDPOINT, timeout=15)
    resp.raise_for_status()
    pairs = resp.json().get("pairs") or []
    return [p for p in pairs if p.get("chainId") == CHAIN_ID and p.get("priceUsd")]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_once() -> None:
    trades = load_trades()
    pairs = fetch_pairs()

    for pair in pairs:
        addr = pair.get("pairAddress")
        base_token = pair.get("baseToken") or {}
        token_addr = base_token.get("address")
        symbol = base_token.get("symbol", "UNKNOWN")

        if not addr or not token_addr:
            continue

        price = float(pair["priceUsd"])
        liquidity = float((pair.get("liquidity") or {}).get("usd") or 0.0)

        # Yeni coin ise önce %0 vergi ve honeypot kontrolü yap
        if addr not in trades:
            if not is_safe_token(token_addr, CHAIN_ID):
                print(f"[{symbol}] ELENDİ (Vergi > %0, satım yasağı veya veri yok)")
                continue

            trades[addr] = {
                "pair_address": addr,
                "token_address": token_addr,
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
            print(f"[{symbol}] GİRİŞ YAPILDI (%0 vergi, güvenli)")
            continue

        row = trades[addr]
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
