"""Generate a seeded day of synthetic transaction exceptions (JSON Lines).

  python -m data.generate --n 2000 --out data/sample_day.jsonl

All names, accounts and amounts are synthetic.
"""
import argparse
import json
import random
from datetime import datetime, timedelta, timezone

FIRST = ["Jane", "Omar", "Priya", "Luis", "Mei", "Sam", "Ana", "Kofi", "Ivan", "Noor"]
LAST = ["Doe", "Khan", "Patel", "Garcia", "Chen", "Lee", "Silva", "Mensah", "Petrov", "Ali"]
PAYEES = ["Acme Corp", "Northwind Utilities", "Contoso Insurance", "Fabrikam Realty", "Tailspin Tuition"]


def generate(n: int, seed: int = 7, prefix: str = "T") -> list[dict]:
    """prefix: transaction-ID prefix. Different runs against one service need different
    prefixes; reusing an ID with new content would read as a replay of the old transaction."""
    rng = random.Random(seed)
    start = datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
    rows: list[dict] = []
    for i in range(n):
        holder = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        ts = (start + timedelta(seconds=rng.randint(0, 36000))).isoformat()
        base = {"txn_id": f"{prefix}-{i:05d}", "account_id": f"ACC-{rng.randint(1000, 1999)}", "currency": "USD",
                "account_holder_name": holder, "payee_name": holder, "created_at": ts, "exception_note": ""}
        kind = rng.choices(["ach", "dup", "amt", "name", "wd", "noise"], weights=[30, 15, 25, 10, 5, 15])[0]
        if kind == "ach":
            rows.append({**base, "txn_type": "ACH_DEPOSIT", "amount": round(rng.uniform(50, 15000), 2),
                         "ach_return_code": rng.choice(["R01", "R01", "R09", "R02", "R03", "R10"])})
        elif kind == "dup" and rows:
            payee = rng.choice(PAYEES)
            amt = round(rng.uniform(100, 12000), 2)
            # The original is a settled payment, not an exception: it goes to the payment-history
            # feed (feed=history) that duplicate checks look up, and is never triaged itself.
            orig = {**base, "txn_id": f"{prefix}-{i:05d}-O", "txn_type": "DISBURSEMENT", "amount": amt,
                    "payee_name": payee, "feed": "history"}
            rows.append(orig)
            rows.append({**base, "txn_type": "DISBURSEMENT", "amount": amt, "payee_name": payee,
                         "related_txn_ids": [orig["txn_id"]]})
        elif kind == "amt":
            instructed = round(rng.uniform(500, 20000), 2)
            delta = rng.choice([0.01, 0.25, 0.5, 1.0, 3.0, 40.0, 250.0])
            rows.append({**base, "txn_type": "SETTLEMENT", "amount": instructed, "instructed_amount": instructed,
                         "settled_amount": round(instructed - delta, 2)})
        elif kind == "name":
            rows.append({**base, "txn_type": "TRANSFER", "amount": round(rng.uniform(50, 9000), 2),
                         "payee_name": f"{rng.choice(FIRST)} {rng.choice(LAST)}x"})
        elif kind == "wd":
            rows.append({**base, "txn_type": "WITHDRAWAL", "amount": round(rng.uniform(50000, 250000), 2)})
        else:
            rows.append({**base, "txn_type": "SETTLEMENT", "amount": round(rng.uniform(10, 5000), 2),
                         "exception_note": "recon break, details pending"})
    return rows


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="data/sample_day.jsonl")
    args = ap.parse_args()
    rows = generate(args.n, args.seed)
    with open(args.out, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    print(f"wrote {len(rows)} transactions to {args.out}")
