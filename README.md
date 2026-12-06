# BondCert — a bond pricing engine whose every price carries a proof

**VIT × Yubi Engineering Campus Challenge · Problem 1: High-Precision Bond Pricing Engine**
Harshit Raj · VIT Vellore · 23BCE0190

Most pricing code answers "what is the price?". BondCert also answers **"how do you know the last paisa is right?"**
Each result is rounded with a *certified* method and ships with a certificate: the numerical tier used, the proven error
bound, SHA-256 hashes of the normalised input and the result, and (on request) agreement with an independent
80-digit oracle. If correct rounding cannot be proven, the engine returns an error rather than a guess.

![dashboard](docs/screenshots/dashboard.png)

## Run it (one command)

```bash
make run          # Docker: build the image, price the sample portfolio, oracle-audit 500 random bonds, benchmark; exits PASS/FAIL
```

`make run` builds the hash-pinned image and runs the whole pipeline end to end on the bundled sample data: a certified
price table for 12 sample bonds (each re-verified by the independent 80-digit oracle), a 500-bond self-audit and a quick
benchmark. The run itself takes about 10 seconds; image build time dominates the 3-minute budget. The exit code is 0 only
if every price agrees with the oracle and every invariant holds.

```bash
make serve                        # same image, then serve the dashboard + API on http://localhost:8000
make run INPUT=my_requests.json   # price YOUR OWN requests (a JSON list in the /v1/price format) instead of the samples
make run-local                    # no Docker: creates .venv from the hash-pinned lock (Linux, macOS and Windows)
make serve-local                  # dashboard without Docker
```

No `make`? The same thing by hand (any OS, Python 3.13):

```bash
python -m venv .venv && .venv/bin/pip install --require-hashes --no-deps -r requirements-dev.lock   # Windows: .venv\Scripts\pip
PYTHONPATH=src .venv/bin/python -m bondcert demo            # add --serve for the dashboard, --input FILE for your own data
```

Every dependency is pinned **with hashes** (`requirements.lock`, installed with `pip --require-hashes --no-deps`).

```bash
make test         # 189 tests: invariants, properties, Excel + QuantLib parity, adversarial inputs, regressions, determinism
make check        # what CI runs: ruff + mypy --strict + tests with a 90% coverage gate
make test-full    # 10x more property-test examples
make audit        # fuzz 5000 random bonds against the oracle
make bench        # full benchmark (JSON)
make docker-test  # the whole suite inside the container build
```

## What is in the box

| Area | What it does | Where |
|---|---|---|
| Certified pricing | Exact / float-with-proof / interval tiers, fail-closed | `certify.py`, `kernel.py` |
| Conventions | ACT/365F, ACT/360, 30/360 US, 30E/360, ACT/ACT ICMA, **ACT/ACT SEBI** (366 in leap interest years) | `daycount.py` |
| SEBI cash-flow rules | holiday coupon paid next business day (amount unchanged), redemption on the previous business day, record-date (ex-coupon) window with negative accrued | `schedule.py`, `calendar.py` |
| Instruments | fixed, zero, step-up, amortising, short/long first coupon, EOM, call/put with yield-to-worst | `terms.py`, `schedule.py` |
| Yield solver | Newton with bisection safeguard and a *certified* bracket | `solver.py` |
| Risk | Macaulay, modified duration, convexity, DV01 | `risk.py` |
| Curves | par-curve bootstrap, Z-spread | `curve.py` |
| Demand / elasticity | order-book demand curve, log-log elasticity with bootstrap CI, cutoff price/yield | `demand.py` |
| Self-audit | random bonds priced two independent ways; any disagreement fails | `audit.py` |
| Dashboard | certificate card, draggable price–yield chart, cash-flow waterfall, price time machine, demand curve, Constraint Lab | `static/` |

## Architecture

```
JSON request
   │  terms.py      strict parsing → exact Fractions, hard limits, typed errors
   ▼
schedule.py  maturity-anchored grid → cash flows (SEBI pay-date rules) → flow-weighted LRU keyed by terms hash
   │  context(): accrued interest + exact discount exponents for the settlement date
   ▼
kernel.py    price = Σ cf·exp(−e·L),  L = (m/f)·log1p(y/m)      (NumPy, vectorised across bonds)
   ▼
certify.py   EXACT → FLOAT (proven bound) → INTERVAL (fixed-point enclosure, 64…4096 bits) → UNRESOLVED (error)
   ▼
service.py   price / solve / batch / curve / demand / lab  →  api.py (FastAPI)  ·  cli.py
                                    ▲
                      oracle.py: independent 80-digit direct-power formula (verification only)
```

## API sketch

```bash
curl -s localhost:8000/v1/samples | python -m json.tool | head      # request format
curl -s -X POST 'localhost:8000/v1/price?verify=true' -H 'content-type: application/json' -d @request.json
curl -s -X POST localhost:8000/v1/yield -d '{"terms":{...},"settlement":"2026-12-07","price":{"clean_per100":"98.5"}}'
```
`python -m bondcert price request.json` does the same from the command line (a single request or a JSON list).

Endpoints: `/v1/price`, `/v1/price/batch`, `/v1/yield`, `/v1/chart/price-yield`, `/v1/chart/timeline`, `/v1/zspread`,
`/v1/demand`, `/v1/lab/diff`, `/v1/audit`, `/v1/bench`, `/v1/conventions`, `/health`. Errors are typed JSON
(`{"error": {"code", "message", "details"}}`), including bad query parameters and unknown routes; unexpected failures
return a generic 500 without internals. Pricing runs in a worker thread pool, so a heavy request never blocks `/health`;
bodies are capped at 8 MB while streaming, and a batch has a 120 s budget after which remaining items fail closed with
`DEADLINE_EXCEEDED`.

## How to check the claims yourself

* *Rounding is right:* `make audit` (every request re-priced by `oracle.py`, which shares no code with the kernel).
* *Error bound is real:* the audit reports `max_error_ratio` = worst actual error ÷ proven bound (< 1 always; ~0.13 observed).
* *Interval enclosure is rigorous:* `test_fixed_point_enclosure_contains_the_true_value_and_tightens_with_precision`
  checks it against a 200-digit reference.
* *Matches an outside implementation:* `tests/test_quantlib_crosscheck.py` (QuantLib) and the Excel `PRICE` reference in `tests/helpers.py`.
* *Deterministic:* `tests/test_determinism_audit.py` (golden snapshot, threads, order independence).

## Honest limits

* The holiday calendar `IN_SAMPLE_FIXED` (26 Jan, 15 Aug, 2 Oct, 25 Dec) is a **labelled sample**, not an official NSE/RBI list;
  pass your own dates for real use.
* SEBI conventions follow my reading of the circular; they are covered by hand-computed tests, not by an outside implementation.
* A certificate proves integrity and reproducibility (anyone can recompute it), not authenticity: nothing is signed with a key.
* Under 30/360 US, a coupon period beginning or ending on the last day of February is 28/360 or 29/360 long, so that coupon is
  legitimately smaller (see `docs/DECISIONS.md`, ADR-6).

More: `SUBMISSION.md` · `docs/DECISIONS.md` · `docs/BENCHMARKS.md` · `docs/DEFENSE.md` · `docs/AI_AUDIT_LOG.md`
