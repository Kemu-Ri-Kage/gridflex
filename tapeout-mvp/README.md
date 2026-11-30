# GRIDFLEX Cap, settled on TapeOut

Entry for OKX X Layer **TapeOut Accelerate** (deadline 7 Dec 2026, 23:59 UTC).
This folder lives only on the `hackathon/tapeout-cap` branch and is never
merged into the GRIDFLEX product.

A Texas business caps its power price. Each day of the Cap settles through a
TapeOut circuit on X Layer mainnet: the circuit compares the day's price with
the cap and answers "pays" or "doesn't pay". The price itself comes from
GRIDFLEX's oracle on X Layer testnet, published with the SHA-256 hash of the
raw ERCOT files it was computed from.

| Piece | Where |
| --- | --- |
| Settlement circuit | TapeOut, X Layer mainnet (chain 196): 16-bit comparator, 126 NAND gates, on the existing "Genesis CPU X" processor (circuits contract `0x73153e5fd2acac604d49d6ca9fea27b750718f22`); circuit id after the tape-out |
| Price oracle | GridOracle `0x970cefFC0e75bCa245F3337715992ad520A4D561`, X Layer testnet (chain 1952) |
| Prices | `public/days.json`: 443 days of ERCOT HB_NORTH day-ahead averages (10 Sep 2025 to 29 Nov 2026) with their source hashes, from `data/metrics` on `feat/judging-sprint` |
| Page | `public/`: static HTML and JS, no build, no wallet; reads the chain in the browser |

## Put the circuit on mainnet (once)

Reuses an existing processor (the rules allow it): no BEM, about 0.003 OKB.
The person who owns the wallet runs it in their own terminal:

```
cd web
node tapeout/deploy.ts --processor 0x73153e5fd2acac604d49d6ca9fea27b750718f22            # dry run: prints the cost
TAPEOUT_PRIVATE_KEY=0x... node tapeout/deploy.ts --live --processor 0x73153e5fd2acac604d49d6ca9fea27b750718f22
```

It mints 130 NAND, tapes out, checks five `eval` answers against the local
simulation and writes `web/tapeout/deployed.json`. Copy `circuits` and
`circuitId` from it into `public/config.js`.

Rehearsed on a local fork of X Layer mainnet on 30 Nov 2026: circuit taped out,
all five checks matched, 0.0028 OKB including gas.

## Run it

```
cd tapeout-mvp/public && python3 -m http.server 5210
```

Before the mainnet tape-out, point it at a local fork that has the circuit:
`http://localhost:5210/?rpc=http://127.0.0.1:8549&circuits=0x73153e5f...&circuit=9`.

## Deploy the judges' link

Its own Worker, separate from gridflex-web:

```
cd tapeout-mvp && npx wrangler deploy
```

→ `https://gridflex-tapeout.<account>.workers.dev`

## Limits, said plainly

- The circuit takes 16 bits of cents above a −$50 floor, so it can settle prices
  up to $605; the page offers $300 and $500 protection limits and settles a day
  above the limit at the limit, as the product does.
- The circuit decides whether a day pays. The amount is plain arithmetic in the
  page: hedged MWh × (price − cap), up to the limit.
- Test money only. Nothing on the page sends a transaction.
