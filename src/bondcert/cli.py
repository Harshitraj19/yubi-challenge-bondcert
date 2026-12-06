"""Command line: ``python -m bondcert <demo|audit|bench|price|golden|serve>``.

``demo`` is what ``make run`` executes: it prices the bundled sample portfolio, runs the self-audit
against the independent oracle, runs a short benchmark, prints a report, and (with ``--serve``)
starts the dashboard. It finishes in seconds; the 3-minute budget is almost entirely image build.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from importlib import resources
from typing import Any

from . import ENGINE_ID, service
from .audit import run_audit
from .bench import full_bench, quick_bench
from .errors import BondCertError


def _samples() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads(resources.files("bondcert").joinpath("data/sample_portfolio.json").read_text())
    return data


def _load_json(path: str) -> Any:
    """Read a JSON document from a file or stdin ('-'); exits with status 2 and a clear message."""
    try:
        if path == "-":
            return json.load(sys.stdin)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        print(f"bondcert: cannot read {path}: {exc.strerror}", file=sys.stderr)
    except (ValueError, RecursionError) as exc:
        print(f"bondcert: {path} is not valid JSON: {exc}", file=sys.stderr)
    raise SystemExit(2)


def _portfolio(path: str | None) -> list[Any]:
    if path is None:
        return _samples()
    data = _load_json(path)
    reqs = data if isinstance(data, list) else [data]
    if not reqs:
        print(f"bondcert: {path} contains no requests", file=sys.stderr)
        raise SystemExit(2)
    return reqs


def _table(rows: list[list[str]], header: list[str]) -> str:
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows, strict=True)]
    line = "  ".join(h.ljust(w) for h, w in zip(header, widths, strict=True))
    out = [line, "  ".join("-" * w for w in widths)]
    out += ["  ".join(str(c).ljust(w) for c, w in zip(r, widths, strict=True)) for r in rows]
    return "\n".join(out)


def cmd_demo(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    source = args.input or "the bundled sample portfolio"
    print(f"== {ENGINE_ID}: certified pricing of {source} ==\n")
    rows = []
    priced_ok = True
    for k, req in enumerate(_portfolio(args.input)):
        terms = req.get("terms") if isinstance(req, dict) else None
        label = (terms.get("name") or terms.get("isin")) if isinstance(terms, dict) else None
        name = str(label or f"request {k}")
        try:
            r = service.price(req, verify=True)
        except BondCertError as exc:  # invalid input is reported per row, typed, never a guess
            rows.append([name[:46], "-", "-", "-", "-", "REJECTED", exc.code, exc.message[:60]])
            continue
        c = r["certificate"]
        o = c.get("oracle") or {}
        priced_ok = priced_ok and o.get("status") != "DISAGREE" and c["tier"] != "UNRESOLVED"
        rows.append([name[:46], str(r["yield_pct"]), r["prices"]["clean_per100"], r["prices"]["accrued_per100"],
                     r["prices"]["dirty_per100"], c["tier"], o.get("status", "-"), c["certificate_id"]])
    print(_table(rows, ["bond", "yield%", "clean/100", "accrued/100", "dirty/100", "tier", "oracle", "certificate"]))
    print(f"\n== self-audit: {args.audit_n} random bonds vs an independent 80-digit oracle ==")
    a = run_audit(args.audit_n, seed=20260606)
    print(f"agree {a['agree']}/{a['priced']}  disagree {a['disagree']}  bound held: {a['bound_holds']}  "
          f"worst actual/proven error: {a['max_error_ratio']:.3f}  tiers: {a['tiers']}  ({a['seconds']:.2f}s)")
    print("\n== benchmark (quick) ==")
    b = quick_bench()
    s = b["single_request"]
    print(f"single request p50 {s['p50_us'] / 1000:.2f} ms  p95 {s['p95_us'] / 1000:.2f} ms  p99 {s['p99_us'] / 1000:.2f} ms")
    print(f"vectorised kernel {b['kernel_bonds_per_s']:,.0f} bonds/s  ({b['speedup_vs_80digit_oracle']:.0f}x the 80-digit oracle)")
    ok = a["pass"] and priced_ok
    print(f"\n{'PASS' if ok else 'FAIL'} in {time.perf_counter() - t0:.1f}s")
    if args.serve and ok:
        return cmd_serve(args)
    return 0 if ok else 1


def cmd_audit(args: argparse.Namespace) -> int:
    a = run_audit(args.n, seed=args.seed)
    print(json.dumps(a, indent=2, sort_keys=True))
    return 0 if a["pass"] else 1


def cmd_bench(args: argparse.Namespace) -> int:
    print(json.dumps(full_bench(args.n), indent=2, sort_keys=True))
    return 0


def cmd_price(args: argparse.Namespace) -> int:
    """Price one request object, or a JSON list of requests (each item: a result or a typed error)."""
    req = _load_json(args.file)
    if isinstance(req, list):
        results = service.price_batch(req, detail=True, verify=True)
        print(json.dumps(results, indent=2))
        return 2 if any("error" in r for r in results) else 0
    try:
        print(json.dumps(service.price(req, verify=True), indent=2))
    except BondCertError as exc:
        print(json.dumps(exc.to_dict(), indent=2), file=sys.stderr)
        return 2
    return 0


def cmd_golden(args: argparse.Namespace) -> int:
    out = {}
    for req in _samples():
        r = service.price(req)
        out[req["terms"]["isin"]] = {"prices": r["prices"], "certificate_id": r["certificate"]["certificate_id"],
                                     "input_sha256": r["certificate"]["input_sha256"], "result_sha256": r["certificate"]["result_sha256"]}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1, sort_keys=True)
    print(f"wrote {args.out}; review the diff before committing")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    print(f"\nDashboard: http://{'localhost' if args.host in ('0.0.0.0', '127.0.0.1') else args.host}:{args.port}/  (Ctrl-C to stop)")
    uvicorn.run("bondcert.api:app", host=args.host, port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bondcert", description=__doc__.splitlines()[0] if __doc__ else "")
    sub = p.add_subparsers(dest="cmd", required=True)

    def net(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--host", default="127.0.0.1")
        sp.add_argument("--port", type=int, default=8000)

    d = sub.add_parser("demo", help="price samples, audit, quick benchmark; optionally serve the dashboard")
    d.add_argument("--serve", action="store_true")
    d.add_argument("--audit-n", type=int, default=500)
    d.add_argument("--input", default=None, help="JSON file with a list of requests to price instead of the samples")
    net(d)
    d.set_defaults(fn=cmd_demo)
    a = sub.add_parser("audit", help="fuzz the engine against the independent oracle")
    a.add_argument("-n", type=int, default=2000)
    a.add_argument("--seed", type=int, default=20260606)
    a.set_defaults(fn=cmd_audit)
    b = sub.add_parser("bench", help="full benchmark (JSON)")
    b.add_argument("-n", type=int, default=2000)
    b.set_defaults(fn=cmd_bench)
    pr = sub.add_parser("price", help="price a request or a list of requests from a JSON file ('-' = stdin), oracle-verified")
    pr.add_argument("file")
    pr.set_defaults(fn=cmd_price)
    g = sub.add_parser("golden", help="regenerate tests/golden_sample_portfolio.json")
    g.add_argument("--out", default="tests/golden_sample_portfolio.json")
    g.set_defaults(fn=cmd_golden)
    s = sub.add_parser("serve", help="start the HTTP API and dashboard")
    net(s)
    s.set_defaults(fn=cmd_serve)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
