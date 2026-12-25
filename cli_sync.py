import asyncio
import json
import logging
import sys

import config
import db
import portfolio

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


async def main() -> None:
    config.validate_config(require_bot=False)
    force = "--force" in sys.argv
    await db.init_db()
    data = await portfolio.sync_all_data(force_resync_history=force)
    print(json.dumps(data["totals"], ensure_ascii=False, indent=2))
    print("\n--- WALLETS ---")
    for chain, w in data["wallets"].items():
        print(
            f"{chain}: cur=${w['current_usd']:.2f} ({w['current_irt']:,.0f} IRT) | "
            f"dep=${w['deposited_usd']:.2f} wd=${w['withdrawn_usd']:.2f} net=${w['net_invested_usd']:.2f} | "
            f"pnl=${w['pnl_usd']:+.2f} ({w['pnl_usd_pct']:+.2f}%) | "
            f"pnl_irt={w['pnl_irt']:+,.0f} ({w['pnl_irt_pct']:+.2f}%) | txs={w['tx_count']}"
        )
        for h in w["holdings"]:
            print(f"   - {h['symbol']}: amt={h['amount']:.4f} val=${h['value_usd']:.2f} staked={h['staked']}")
    print(f"\nTotal detected external txs: {len(data['transactions'])}")
    for tx in data["transactions"][:12]:
        print(
            f"   {tx['date_str']} {tx['chain']} {tx['direction']} "
            f"{tx['amount']:.4f} {tx['asset']} @ ${tx['usd_price']:.2f} = ${tx['usd_value']:.2f} "
            f"(IRT rate={tx['irt_rate']:,.0f} -> {tx['irt_value']:,.0f} IRT)"
        )


if __name__ == "__main__":
    asyncio.run(main())
