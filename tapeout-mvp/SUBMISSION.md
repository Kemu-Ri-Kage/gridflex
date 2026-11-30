# TapeOut Accelerate submission: GRIDFLEX Cap

Fields marked [after tape-out] are filled once the circuit is on mainnet.

## Project name
GRIDFLEX Cap: Texas power price protection, settled by a TapeOut circuit

## One line
A Texas business caps what it pays for power; every day of the Cap settles through a TapeOut circuit on X Layer that anyone can check.

## Product
Texas businesses that run around the clock buy power at a price that moves every day. One cold snap can more than double a month's bill: January 2026 averaged $80.27 per MWh against $34 on an average day, with two days near $690.

GRIDFLEX Cap sets a ceiling. The business picks its load, how much of it to cover, a cap price and a protection limit, and pays a fee up front. On every day the ERCOT North day-ahead average ends above the cap, it is paid the difference on the covered share, up to the limit. A 10 MW site that bought an 80% Cap at $45 on 31 December 2025 would have paid $51.37 per MWh for January instead of $80.27, for $16,339 up front.

Each day settles in three public steps. The day's 24 hourly prices are saved and hashed. GRIDFLEX's oracle on X Layer publishes the average with that hash and makes it final after a one-hour dispute window. A TapeOut circuit then compares the price with the cap and answers "pays" or "doesn't pay". The page calls that circuit for every day of the period; anyone can call it too.

## How TapeOut is used
- The settlement rule is a TapeOut circuit: a 16-bit comparator built from 126 NAND gates (130 transistors with TapeOut's output buffers), taped out on X Layer mainnet on the existing Genesis CPU X processor.
- Inputs: the day's price and the cap, each in cents above a −$50 floor. Output bit 0 = price above the cap (the Cap pays), bit 1 = below.
- The page reads `eval` live for every day; the summary shows how often the circuit and the plain arithmetic agree (31 of 31 in January 2026 in our fork rehearsal).
- New during the event: the circuit, its test suite (every 8-bit pair, 50,000 16-bit pairs), the deploy script that reuses an existing processor, and this page.

## Target users and how we reach them
Large 24/7 loads in ERCOT that pay index prices: data centres, bitcoin miners, cold storage, small manufacturers. First through energy brokers and the Texas data-centre and mining communities, with free "practice Caps" that follow a real month before any money moves.

## Revenue model
A fee on every Cap ($0.25 per MWh plus a risk margin), paid up front. The pool that writes the Caps keeps the rest of the premium and locks the full worst case before the Cap starts, so it can always pay. Later: larger customers through brokers, and passing near-term risk to regulated venues.

## Why users pay and keep using it
The power bill is the budget line a finance team cannot control. A Cap turns it into a known maximum on the covered share, checked by code anyone can call instead of a counterparty's word, and it renews month by month with the seasons that hurt most.

## Addresses and links
- Access link: https://gridflex-tapeout.teslenko-platon.workers.dev [after deploy]
- Processor (circuits contract), X Layer mainnet: 0x73153e5fd2acac604d49d6ca9fea27b750718f22 (Genesis CPU X)
- Circuit ID: [after tape-out]
- Price oracle, X Layer testnet: 0x970cefFC0e75bCa245F3337715992ad520A4D561
- Code: branch hackathon/tapeout-cap, folder tapeout-mvp/ and web/lib/tapeout-comparator.ts

## What is live and what is a prototype
- Live: the circuit on X Layer mainnet; the oracle on X Layer testnet with prices published and final for 9 to 18 Nov 2026; the page reading both.
- Prototype: Cap pricing and payouts are computed in the page on real prices; no money moves. Real-money Caps wait for a derivatives lawyer's advice and an audit.

## Demo video script (under 3 minutes)
1. 0:00 to 0:20. The problem: January 2026 chart, two days near $690, the month at $80 against $34 normally.
2. 0:20 to 0:55. Build a Cap: 10 MW, 80%, cap $45, limit $500, January 2026. Cost $16,339 up front; January drops to $51.37. Note under the result: the Cap limits the covered share, not the whole bill.
3. 0:55 to 1:40. Settle all 31 days: the circuit answers for each day, 7 pay, 31 of 31 agree. Open the circuit on OKLink.
4. 1:40 to 2:10. November 2026: each price "Final, matches" on the oracle, its raw-data hash beside it.
5. 2:10 to 2:40. Who buys and how GRIDFLEX earns.
6. 2:40 to 2:55. What is live and what is next.
