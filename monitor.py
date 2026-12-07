#!/usr/bin/env python3
"""
Autonomous On-Chain Proof-of-Life & Drain Failsafe Monitor.
Designed for zero-cost execution via GitHub Actions against Solana RPC.
"""

import hashlib
import hmac
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

# ---------------------------------------------------------------------------
# Configuration & Protocol Constants
# ---------------------------------------------------------------------------
DEFAULT_RPC_URL = "https://api.devnet.solana.com"
STATE_PATH = Path("data/state.json")
DEADMAN_WINDOW_DAYS = 180
MAX_SIGNATURES_TO_FETCH = 25
RPC_MAX_RETRIES = 5
WEBHOOK_MAX_RETRIES = 3

SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SPL_TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

# Standard Solana Stake, WSOL wrap, and major DeFi program IDs excluded from
# single-window drain false positives.
SAFE_STAKING_AND_DEFI_PROGRAMS: Set[str] = {
    "Stake11111111111111111111111111111111111111",  # Native Solana Stake Program
    "So11111111111111111111111111111111111111112",  # Native Wrapped SOL (WSOL)
    "SPoo1Ku8WFXoNDMHPsrGSTSG1Y47rzgn41SLUNakuHy",  # SPL Stake Pool
    "MarBmsSgKXdrN1egZf5sqe1TMai9K1rChYNDJgjq7aD",  # Marinade Finance
    "Jito4APyf642JPZPx3hGc6WWJ8zPKtRbRs4P815Awbb",  # Jito Stake Pool
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",  # Jupiter v6 Aggregator
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca Whirlpools
    "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD",  # Kamino Lend
}


# ---------------------------------------------------------------------------
# Privacy & Cryptographic Helpers
# ---------------------------------------------------------------------------
def compute_state_hmac(state_without_sig: Dict[str, Any], secret: str) -> str:
    canonical = json.dumps(
        state_without_sig, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def deterministic_epoch_jitter(secret: str) -> int:
    """Deterministic HMAC-derived jitter in [0, 43199] seconds (< 12 hours)."""
    digest = hmac.new(
        secret.encode("utf-8"), b"epoch-jitter-v1", hashlib.sha256
    ).digest()
    return int.from_bytes(digest[:4], "big") % 43200


def anonymize_mint(mint_address: str, secret: str) -> str:
    """Key SPL balance buckets by a keyed hash to prevent mint fingerprinting."""
    tag = hmac.new(
        secret.encode("utf-8"), f"mint:{mint_address}".encode("utf-8"), hashlib.sha256
    ).hexdigest()[:12]
    return f"spl_{tag}"


def power_of_two_bucket(raw_amount: int) -> int:
    """Coarse floor(log2(balance)) bucket; returns -1 for zero balance."""
    if raw_amount <= 0:
        return -1
    return raw_amount.bit_length() - 1


def bucketize_epoch(unix_ts: int, secret: str) -> int:
    """Round down to 24-hour UTC day boundary plus deterministic HMAC jitter."""
    day_floor = (int(unix_ts) // 86400) * 86400
    return day_floor + deterministic_epoch_jitter(secret)


def recover_epoch_from_bucket(epoch_bucket: int, secret: str) -> int:
    return int(epoch_bucket) - deterministic_epoch_jitter(secret)


# ---------------------------------------------------------------------------
# Sanitized Networking (Zero-Leak Error Handling)
# ---------------------------------------------------------------------------
def rpc_call(
    rpc_url: str, method: str, params: List[Any]
) -> Tuple[bool, Optional[Any]]:
    """
    Execute a Solana JSON-RPC call with exponential backoff on HTTP 429/5xx.
    Logs only HTTP status codes or exception class names—never URLs or payloads.
    """
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    backoff = 1.5

    for attempt in range(1, RPC_MAX_RETRIES + 1):
        try:
            resp = requests.post(rpc_url, json=payload, timeout=20)
            status = resp.status_code

            if status == 429 or status >= 500:
                print(
                    f"[RPC] {method} returned HTTP {status} "
                    f"(attempt {attempt}/{RPC_MAX_RETRIES}); backing off."
                )
                time.sleep(backoff)
                backoff *= 2
                continue

            if status != 200:
                print(f"[RPC] {method} failed with HTTP {status}.")
                return False, None

            body = resp.json()
            if "error" in body:
                err_code = body["error"].get("code", "unknown")
                print(f"[RPC] {method} JSON-RPC error code: {err_code}.")
                if err_code == -32005:  # Rate limit / node unhealthy
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                return False, None

            return True, body.get("result")

        except requests.Timeout:
            print(f"[RPC] {method} timed out (attempt {attempt}/{RPC_MAX_RETRIES}).")
        except requests.RequestException as exc:
            print(
                f"[RPC] {method} network error ({type(exc).__name__}, "
                f"attempt {attempt}/{RPC_MAX_RETRIES})."
            )
        except ValueError:
            print(f"[RPC] {method} returned invalid JSON.")
            return False, None

        time.sleep(backoff)
        backoff *= 2

    return False, None


def dispatch_webhooks(webhooks_csv: str, event_payload: Dict[str, Any]) -> bool:
    """
    Deliver alert or recovery payload redundantly to all configured webhooks.
    Never logs webhook URLs, payloads, or raw tracebacks.
    """
    urls = [u.strip() for u in webhooks_csv.split(",") if u.strip()]
    if not urls:
        print("[WEBHOOK] No beneficiary webhooks configured.")
        return False

    any_success = False
    for idx, url in enumerate(urls, start=1):
        backoff = 1.5
        delivered = False
        for attempt in range(1, WEBHOOK_MAX_RETRIES + 1):
            try:
                resp = requests.post(url, json=event_payload, timeout=15)
                status = resp.status_code
                if 200 <= status < 300:
                    print(f"[WEBHOOK] Endpoint #{idx} delivered (HTTP {status}).")
                    delivered = True
                    any_success = True
                    break
                print(
                    f"[WEBHOOK] Endpoint #{idx} returned HTTP {status} "
                    f"(attempt {attempt}/{WEBHOOK_MAX_RETRIES})."
                )
            except requests.RequestException as exc:
                print(
                    f"[WEBHOOK] Endpoint #{idx} error ({type(exc).__name__}, "
                    f"attempt {attempt}/{WEBHOOK_MAX_RETRIES})."
                )
            time.sleep(backoff)
            backoff *= 2

        if not delivered:
            print(f"[WEBHOOK] Endpoint #{idx} exhausted retries.")

    return any_success


# ---------------------------------------------------------------------------
# State Verification & Persistence
# ---------------------------------------------------------------------------
def load_and_verify_state(secret: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Returns (state_dict_or_None, is_tampered).
    Skips verification only on initial bootstrap when state.json does not exist.
    """
    if not STATE_PATH.exists():
        print("[STATE] No existing state.json found; entering initial bootstrap.")
        return None, False

    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or "hmac_sha256" not in raw:
            return None, True

        provided_sig = str(raw["hmac_sha256"])
        unsigned = {k: v for k, v in raw.items() if k != "hmac_sha256"}
        expected_sig = compute_state_hmac(unsigned, secret)

        if not hmac.compare_digest(provided_sig, expected_sig):
            return None, True

        print("[STATE] Existing state.json HMAC-SHA256 verified.")
        return raw, False
    except (OSError, ValueError, TypeError):
        return None, True


def save_signed_state(state_without_sig: Dict[str, Any], secret: str) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    signed = dict(state_without_sig)
    signed["hmac_sha256"] = compute_state_hmac(state_without_sig, secret)
    STATE_PATH.write_text(
        json.dumps(signed, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print("[STATE] Updated HMAC-signed data/state.json.")


# ---------------------------------------------------------------------------
# Solana On-Chain Inspection
# ---------------------------------------------------------------------------
def extract_all_account_keys(tx_result: Dict[str, Any]) -> Tuple[List[str], int]:
    """
    Extract flat base58 accountKeys and numRequiredSignatures from a
    json-encoded v0/legacy transaction, plus loaded ALT addresses for program checks.
    """
    tx = tx_result.get("transaction") or {}
    msg = tx.get("message") or {}
    header = msg.get("header") or {}

    static_keys = msg.get("accountKeys") or []
    num_req_sigs = int(header.get("numRequiredSignatures", 0))

    meta = tx_result.get("meta") or {}
    loaded = meta.get("loadedAddresses") or {}
    all_keys = (
        list(static_keys)
        + list(loaded.get("writable") or [])
        + list(loaded.get("readonly") or [])
    )
    return all_keys, num_req_sigs


def inspect_recent_transactions(
    rpc_url: str, wallet_address: str, window_start_utc: int
) -> Tuple[Optional[int], bool]:
    """
    Query recent un-errored transactions for wallet_address.
    Returns:
      - latest_verified_signer_block_time (int or None)
      - recent_window_used_safe_program (bool): True if any tx since window_start_utc
        invoked a standard Stake, WSOL wrap, or allowlisted DeFi program.
    """
    ok, sig_list = rpc_call(
        rpc_url,
        "getSignaturesForAddress",
        [wallet_address, {"limit": MAX_SIGNATURES_TO_FETCH}],
    )
    if not ok or not isinstance(sig_list, list):
        print("[SOLANA] Could not fetch signature history; preserving timer.")
        return None, False

    latest_signer_ts: Optional[int] = None
    window_used_safe_program = False

    for sig_info in sig_list:
        if sig_info.get("err") is not None:
            continue

        sig = sig_info.get("signature")
        sig_block_time = sig_info.get("blockTime")
        if not sig:
            continue

        # Stop inspecting older transactions once we have a verified heartbeat
        # and are past the current drain-check window.
        if (
            latest_signer_ts is not None
            and isinstance(sig_block_time, int)
            and sig_block_time < window_start_utc
        ):
            break

        tx_ok, tx_result = rpc_call(
            rpc_url,
            "getTransaction",
            [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0}],
        )

        # If pruned (null) or rate-limited after retries, skip without resetting timer.
        if not tx_ok or tx_result is None:
            continue

        meta = tx_result.get("meta") or {}
        if meta.get("err") is not None:
            continue

        all_keys, num_req_sigs = extract_all_account_keys(tx_result)
        static_keys = (
            (tx_result.get("transaction") or {})
            .get("message", {})
            .get("accountKeys", [])
        )
        signers_slice = static_keys[:num_req_sigs]

        tx_block_time = tx_result.get("blockTime")
        if not isinstance(tx_block_time, int):
            tx_block_time = sig_block_time if isinstance(sig_block_time, int) else None

        # Proof-of-Life: wallet must appear in cryptographic signers slice
        # (supports gasless/relayed transactions where accountKeys[0] is a relayer).
        if wallet_address in signers_slice and tx_block_time is not None:
            if latest_signer_ts is None or tx_block_time > latest_signer_ts:
                latest_signer_ts = tx_block_time

        # Drain False-Positive Filter: check if recent tx interacted with Stake/DeFi.
        if tx_block_time is not None and tx_block_time >= window_start_utc:
            if any(key in SAFE_STAKING_AND_DEFI_PROGRAMS for key in all_keys):
                window_used_safe_program = True

    return latest_signer_ts, window_used_safe_program


def fetch_balance_buckets(
    rpc_url: str, wallet_address: str, secret: str
) -> Optional[Dict[str, int]]:
    """
    Query native SOL and SPL (Token + Token-2022) balances and return coarse
    floor(log2(balance)) buckets keyed by 'SOL' and HMAC-anonymized mint tags.
    """
    ok_sol, sol_res = rpc_call(rpc_url, "getBalance", [wallet_address])
    if not ok_sol or not isinstance(sol_res, dict) or "value" not in sol_res:
        print("[SOLANA] Failed to fetch native SOL balance.")
        return None

    buckets: Dict[str, int] = {"SOL": power_of_two_bucket(int(sol_res["value"]))}
    mint_totals: Dict[str, int] = {}

    for program_id in (SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID):
        ok_spl, spl_res = rpc_call(
            rpc_url,
            "getTokenAccountsByOwner",
            [wallet_address, {"programId": program_id}, {"encoding": "jsonParsed"}],
        )
        if not ok_spl or not isinstance(spl_res, dict):
            print("[SOLANA] Failed to fetch SPL token accounts; skipping drain check.")
            return None

        for acct in spl_res.get("value") or []:
            info = (
                acct.get("account", {})
                .get("data", {})
                .get("parsed", {})
                .get("info", {})
            )
            mint = info.get("mint")
            amount_str = (info.get("tokenAmount") or {}).get("amount")
            if mint and amount_str is not None:
                mint_totals[mint] = mint_totals.get(mint, 0) + int(amount_str)

    for mint, total_raw in mint_totals.items():
        buckets[anonymize_mint(mint, secret)] = power_of_two_bucket(total_raw)

    return buckets


def detect_bucket_drop(
    prev_buckets: Dict[str, int], curr_buckets: Dict[str, int]
) -> bool:
    """
    True if native SOL or any previously tracked SPL token dropped by >= 1
    power-of-two bucket (>50% drop or emptied) in a single check window.
    """
    for asset_key, prev_bucket in prev_buckets.items():
        if prev_bucket < 0:
            continue
        curr_bucket = curr_buckets.get(asset_key, -1)
        if curr_bucket <= prev_bucket - 1:
            return True
    return False


# ---------------------------------------------------------------------------
# Main Execution
# ---------------------------------------------------------------------------
def main() -> int:
    wallet_address = os.environ.get("SOLANA_WALLET_ADDRESS", "").strip()
    webhooks_csv = os.environ.get("BENEFICIARY_WEBHOOKS", "").strip()
    recovery_payload = os.environ.get("ENCRYPTED_RECOVERY_PAYLOAD", "").strip()
    hmac_secret = os.environ.get("STATE_HMAC_SECRET", "").strip()
    rpc_url = os.environ.get("SOLANA_RPC_URL", "").strip() or DEFAULT_RPC_URL

    if not wallet_address or not hmac_secret:
        print("[CONFIG] Missing required secrets (SOLANA_WALLET_ADDRESS / STATE_HMAC_SECRET).")
        return 1

    now_dt = datetime.now(timezone.utc)
    now_utc = int(now_dt.timestamp())
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Verify existing state integrity before taking any action
    prev_state, is_tampered = load_and_verify_state(hmac_secret)
    if is_tampered:
        print("[SECURITY] Tampering detected in data/state.json! Aborting release.")
        dispatch_webhooks(
            webhooks_csv,
            {
                "event": "SECURITY_TAMPER_ALERT",
                "status": "ALERT",
                "timestamp_utc": now_iso,
                "message": (
                    "State integrity check failed (HMAC-SHA256 mismatch). "
                    "Automated payload release has been aborted."
                ),
            },
        )
        return 1

    # Determine previous check window start for drain false-positive inspection
    if prev_state and prev_state.get("last_checked_utc"):
        try:
            prev_checked_dt = datetime.strptime(
                prev_state["last_checked_utc"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
            window_start_utc = int(prev_checked_dt.timestamp()) - 300
        except ValueError:
            window_start_utc = now_utc - 43200
    else:
        window_start_utc = now_utc - 43200

    # 2. Verify on-chain Proof-of-Life & inspect recent programs
    latest_signer_ts, used_safe_program = inspect_recent_transactions(
        rpc_url, wallet_address, window_start_utc
    )

    if prev_state and "last_active_epoch_bucket" in prev_state:
        prev_active_utc = recover_epoch_from_bucket(
            prev_state["last_active_epoch_bucket"], hmac_secret
        )
    else:
        prev_active_utc = now_utc

    if latest_signer_ts is not None:
        effective_last_active_utc = max(latest_signer_ts, prev_active_utc)
        print("[HEARTBEAT] Verified cryptographic signer activity on-chain.")
    else:
        effective_last_active_utc = prev_active_utc
        print("[HEARTBEAT] No newer verified signer activity in recent window.")

    # 3. Anti-Drift Countdown (strict UTC elapsed math)
    elapsed_days = (now_utc - effective_last_active_utc) / 86400.0
    days_remaining = max(0.0, float(DEADMAN_WINDOW_DAYS) - elapsed_days)
    days_remaining_bucket = round(days_remaining)

    # 4. SPL-Aware Drain Protection
    curr_buckets = fetch_balance_buckets(rpc_url, wallet_address, hmac_secret)
    prev_buckets = (prev_state or {}).get("balance_buckets") or {}

    drain_alert = False
    if curr_buckets is not None and prev_buckets:
        if detect_bucket_drop(prev_buckets, curr_buckets) and not used_safe_program:
            drain_alert = True
            print("[DRAIN] Sudden >=1 power-of-two bucket drop detected outside Stake/DeFi.")
        elif detect_bucket_drop(prev_buckets, curr_buckets) and used_safe_program:
            print("[DRAIN] Balance bucket drop matched Stake/WSOL/DeFi activity; suppressed.")

    effective_buckets = curr_buckets if curr_buckets is not None else prev_buckets

    # 5. Determine Status & Trigger Notifications
    prev_status = (prev_state or {}).get("status", "HEALTHY")

    if days_remaining == 0.0:
        status = "RELEASED"
        if prev_status != "RELEASED":
            print("[RELEASE] Countdown reached 0 days; dispatching recovery payload.")
            dispatch_webhooks(
                webhooks_csv,
                {
                    "event": "PROOF_OF_LIFE_RELEASED",
                    "status": "RELEASED",
                    "timestamp_utc": now_iso,
                    "encrypted_recovery_payload": recovery_payload,
                },
            )
    elif drain_alert:
        status = "ALERT"
        dispatch_webhooks(
            webhooks_csv,
            {
                "event": "UNEXPECTED_DRAIN_ALERT",
                "status": "ALERT",
                "timestamp_utc": now_iso,
                "days_remaining_bucket": days_remaining_bucket,
                "message": (
                    "Coarse balance dropped by at least one power-of-two bucket "
                    "without matching Stake/WSOL/DeFi program interaction."
                ),
            },
        )
    else:
        status = "HEALTHY"

    # 6. Persist Privacy-Preserving, HMAC-Signed State
    new_state = {
        "balance_buckets": effective_buckets,
        "days_remaining_bucket": days_remaining_bucket,
        "last_active_epoch_bucket": bucketize_epoch(
            effective_last_active_utc, hmac_secret
        ),
        "last_checked_utc": now_iso,
        "status": status,
    }
    save_signed_state(new_state, hmac_secret)
    print(f"[DONE] Status={status}, DaysRemainingBucket={days_remaining_bucket}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())