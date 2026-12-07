#!/usr/bin/env python3
"""
Resilient Solana Devnet Activity Simulator.
- Run 1: Generates Wallet A & Wallet B, saves to wallet.json (gitignored),
         attempts Devnet airdrop with retries (pausing for faucet.solana.com
         if HTTP 429 rate-limited), and creates/mints a test SPL token.
- Run 2+: Loads wallet.json and transfers 1 test SPL token from Wallet A
          to Wallet B to simulate an outbound Proof-of-Life heartbeat.
"""

import json
import os
import struct
import time
from pathlib import Path
from typing import Dict, Any

from solana.rpc.api import Client
from solana.rpc.commitment import Confirmed
from solana.rpc.types import TxOpts
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import CreateAccountParams, create_account
from solders.transaction import Transaction

RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.devnet.solana.com")
WALLET_FILE = Path("wallet.json")
TOKEN_DECIMALS = 6
MINT_ACCOUNT_LEN = 82

SYSTEM_PROGRAM_ID = Pubkey.from_string("11111111111111111111111111111111")
TOKEN_PROGRAM_ID = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
ASSOCIATED_TOKEN_PROGRAM_ID = Pubkey.from_string(
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
)


def get_ata(owner: Pubkey, mint: Pubkey) -> Pubkey:
    ata, _ = Pubkey.find_program_address(
        [bytes(owner), bytes(TOKEN_PROGRAM_ID), bytes(mint)],
        ASSOCIATED_TOKEN_PROGRAM_ID,
    )
    return ata


def ix_initialize_mint2(mint: Pubkey, decimals: int, authority: Pubkey) -> Instruction:
    # SPL Token InitializeMint2 (opcode 20): u8 tag, u8 decimals, 32B authority, u8 COption::None
    data = struct.pack("<BB32sB", 20, decimals, bytes(authority), 0)
    return Instruction(
        program_id=TOKEN_PROGRAM_ID,
        accounts=[AccountMeta(mint, is_signer=False, is_writable=True)],
        data=data,
    )


def ix_create_ata_idempotent(payer: Pubkey, owner: Pubkey, mint: Pubkey) -> Instruction:
    ata = get_ata(owner, mint)
    return Instruction(
        program_id=ASSOCIATED_TOKEN_PROGRAM_ID,
        accounts=[
            AccountMeta(payer, is_signer=True, is_writable=True),
            AccountMeta(ata, is_signer=False, is_writable=True),
            AccountMeta(owner, is_signer=False, is_writable=False),
            AccountMeta(mint, is_signer=False, is_writable=False),
            AccountMeta(SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
            AccountMeta(TOKEN_PROGRAM_ID, is_signer=False, is_writable=False),
        ],
        data=b"\x01",  # CreateIdempotent
    )


def ix_mint_to(
    mint: Pubkey, dest_ata: Pubkey, authority: Pubkey, amount: int
) -> Instruction:
    # SPL Token MintTo (opcode 7)
    data = struct.pack("<BQ", 7, amount)
    return Instruction(
        program_id=TOKEN_PROGRAM_ID,
        accounts=[
            AccountMeta(mint, is_signer=False, is_writable=True),
            AccountMeta(dest_ata, is_signer=False, is_writable=True),
            AccountMeta(authority, is_signer=True, is_writable=False),
        ],
        data=data,
    )


def ix_spl_transfer(
    source_ata: Pubkey, dest_ata: Pubkey, owner: Pubkey, amount: int
) -> Instruction:
    # SPL Token Transfer (opcode 3)
    data = struct.pack("<BQ", 3, amount)
    return Instruction(
        program_id=TOKEN_PROGRAM_ID,
        accounts=[
            AccountMeta(source_ata, is_signer=False, is_writable=True),
            AccountMeta(dest_ata, is_signer=False, is_writable=True),
            AccountMeta(owner, is_signer=True, is_writable=False),
        ],
        data=data,
    )


def send_and_confirm(client: Client, instructions: list, signers: list) -> str:
    blockhash = client.get_latest_blockhash(Confirmed).value.blockhash
    msg = Message.new_with_blockhash(instructions, signers[0].pubkey(), blockhash)
    tx = Transaction(signers, msg, blockhash)
    resp = client.send_transaction(
        tx, opts=TxOpts(skip_preflight=False, preflight_commitment=Confirmed)
    )
    sig = resp.value
    client.confirm_transaction(sig, commitment=Confirmed)
    return str(sig)


def ensure_devnet_funding(client: Client, pubkey: Pubkey) -> None:
    if client.get_balance(pubkey, commitment=Confirmed).value >= 500_000_000:
        return

    print("Requesting 1 SOL Devnet airdrop for Wallet A...")
    backoff = 2.0
    for attempt in range(1, 4):
        try:
            resp = client.request_airdrop(pubkey, 1_000_000_000)
            client.confirm_transaction(resp.value, commitment=Confirmed)
            if client.get_balance(pubkey, commitment=Confirmed).value > 0:
                print("Airdrop confirmed.")
                return
        except Exception as exc:
            err_str = str(exc)
            print(f"Airdrop attempt {attempt}/3 failed ({type(exc).__name__}).")
            if "429" in err_str or "Too Many Requests" in err_str:
                break
            time.sleep(backoff)
            backoff *= 2

    # Resilient manual fallback when public Devnet airdrop is rate-limited (HTTP 429)
    print("\nDevnet RPC airdrop rate-limited (HTTP 429) or unavailable.")
    print("1. Open https://faucet.solana.com")
    print(f"2. Paste Wallet A's public address: {pubkey}")
    print("3. Request Devnet SOL and wait for confirmation.")
    while True:
        input("\nPress Enter once Wallet A is funded...")
        bal = client.get_balance(pubkey, commitment=Confirmed).value
        if bal > 0:
            print(f"Detected funding: {bal / 1e9:.4f} SOL.")
            return
        print("Balance is still 0 SOL. Please confirm the faucet transfer and try again.")


def bootstrap_run(client: Client) -> None:
    wallet_a = Keypair()
    wallet_b = Keypair()
    mint_kp = Keypair()

    print("=== Run 1: Initial Devnet Bootstrap ===")
    print(f"Wallet A (Monitored)   : {wallet_a.pubkey()}")
    print(f"Wallet B (Counterparty): {wallet_b.pubkey()}")

    # Save keypairs immediately so funding is never lost if interrupted
    state: Dict[str, Any] = {
        "wallet_a_secret": list(bytes(wallet_a)),
        "wallet_b_secret": list(bytes(wallet_b)),
        "mint_address": None,
    }
    WALLET_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    print(f"Saved keypairs to {WALLET_FILE} (gitignored).")

    ensure_devnet_funding(client, wallet_a.pubkey())

    print("\nCreating test SPL token mint and minting 100 tokens to Wallet A...")
    rent_lamports = client.get_minimum_balance_for_rent_exemption(
        MINT_ACCOUNT_LEN
    ).value
    ata_a = get_ata(wallet_a.pubkey(), mint_kp.pubkey())
    initial_supply = 100 * (10**TOKEN_DECIMALS)

    instructions = [
        create_account(
            CreateAccountParams(
                from_pubkey=wallet_a.pubkey(),
                to_pubkey=mint_kp.pubkey(),
                lamports=rent_lamports,
                space=MINT_ACCOUNT_LEN,
                owner=TOKEN_PROGRAM_ID,
            )
        ),
        ix_initialize_mint2(mint_kp.pubkey(), TOKEN_DECIMALS, wallet_a.pubkey()),
        ix_create_ata_idempotent(
            wallet_a.pubkey(), wallet_a.pubkey(), mint_kp.pubkey()
        ),
        ix_mint_to(mint_kp.pubkey(), ata_a, wallet_a.pubkey(), initial_supply),
    ]
    sig = send_and_confirm(client, instructions, [wallet_a, mint_kp])

    state["mint_address"] = str(mint_kp.pubkey())
    WALLET_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    print(f"Test SPL Mint Created : {mint_kp.pubkey()}")
    print(f"Transaction Signature : {sig}")
    print("\nSet Wallet A's public address as GitHub Secret SOLANA_WALLET_ADDRESS.")


def heartbeat_run(client: Client) -> None:
    data = json.loads(WALLET_FILE.read_text(encoding="utf-8"))
    wallet_a = Keypair.from_bytes(bytes(data["wallet_a_secret"]))
    wallet_b = Keypair.from_bytes(bytes(data["wallet_b_secret"]))

    if not data.get("mint_address"):
        print("wallet.json exists but mint_address is missing. Delete wallet.json and re-run.")
        return

    mint = Pubkey.from_string(data["mint_address"])
    ata_a = get_ata(wallet_a.pubkey(), mint)
    ata_b = get_ata(wallet_b.pubkey(), mint)

    print("=== Run 2+: Simulating Outbound SPL Heartbeat ===")
    print(f"From Wallet A : {wallet_a.pubkey()}")
    print(f"To Wallet B   : {wallet_b.pubkey()}")
    print(f"Test SPL Mint : {mint}")

    amount = 1 * (10**TOKEN_DECIMALS)
    instructions = [
        ix_create_ata_idempotent(wallet_a.pubkey(), wallet_b.pubkey(), mint),
        ix_spl_transfer(ata_a, ata_b, wallet_a.pubkey(), amount),
    ]
    sig = send_and_confirm(client, instructions, [wallet_a])
    print(f"Transferred 1 test SPL token. Signature: {sig}")


def main() -> None:
    client = Client(RPC_URL)
    if not WALLET_FILE.exists():
        bootstrap_run(client)
    else:
        heartbeat_run(client)


if __name__ == "__main__":
    main()