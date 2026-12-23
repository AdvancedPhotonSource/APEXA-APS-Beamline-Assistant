#!/usr/bin/env python3
"""Evaluate APEXA's routed knowledge retrieval — where does it still mess up?

Mirrors the Query-GSAS-II methodology (recall@1/3/6 + MRR against ground-truth
sources), but across ALL APEXA domains and with a routing check:

  * retrieval quality — did the right source come back in the top-k?  (recall@k, MRR)
  * routing accuracy  — did the top hit land in the EXPECTED domain/type?  (the bug
                        you flagged: BCDI/GSAS-II queries landing in MIDAS/HEDM)

Question sets live in knowledge_base/eval/questions_<domain>.json, each entry:
  {
    "question": "...",
    "domain":   "gsas-ii",              # what we scope the query to
    "expect_type":   "gsas-ii",         # the metadata 'type' a correct hit should have
    "ground_truth":  ["substring of a correct source", ...],   # optional, for recall@k
    "category":      "background"       # optional, for per-category breakdown
  }

ground_truth is matched as a case-insensitive substring of the returned `source`
(so you can label with a filename fragment, not a full path). If a question has no
ground_truth, only routing accuracy is scored for it.

Run (needs the embedder env, like index_knowledge):
  APEXA_OFFLINE=1 uv run python scripts/eval_retrieval.py                 # all domains
  APEXA_OFFLINE=1 uv run python scripts/eval_retrieval.py --domain gsas-ii
  ... --k 6 --out eval_results.json

NOTE ON GROUND TRUTH: the shipped question sets are a STARTER drafted for structure;
the labels need a domain expert's review before the numbers are trustworthy. The
harness is the deliverable; the labels are yours to refine.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
EVAL_DIR = REPO / "knowledge_base" / "eval"


def _domain_to_filter(domain: str):
    """Reuse the server's domain router so the eval scopes exactly as production does."""
    sys.path.insert(0, str(REPO))
    try:
        from midas_comprehensive_server import _resolve_knowledge_domain
        return _resolve_knowledge_domain(domain)
    except Exception:
        # Fallback: doc-set domains are a type; others are a technique.
        if domain in ("gsas-ii", "tomo-doc"):
            return (domain, None)
        return (None, domain)


def _hit(sources, ground_truth, k) -> bool:
    gt = [g.lower() for g in ground_truth]
    for s in sources[:k]:
        sl = (s or "").lower()
        if any(g in sl for g in gt):
            return True
    return False


def _reciprocal_rank(sources, ground_truth) -> float:
    gt = [g.lower() for g in ground_truth]
    for i, s in enumerate(sources, 1):
        if any(g in (s or "").lower() for g in gt):
            return 1.0 / i
    return 0.0


def run_domain(path: Path, k: int, retrieval_mode: str):
    from apexa_knowledge_service import query_knowledge
    questions = json.loads(path.read_text())
    rows, n_routed_ok, n_routed = [], 0, 0
    agg = {"n": 0, "r1": 0, "r3": 0, "rk": 0, "mrr": 0.0, "n_gt": 0}
    for q in questions:
        st, tq = _domain_to_filter(q.get("domain", ""))
        res = json.loads(query_knowledge(q["question"], max_results=k,
                                         source_type=st, technique=tq,
                                         retrieval_mode=retrieval_mode))
        ex = res.get("excerpts", []) if res.get("status") == "success" else []
        sources = [e.get("source", "") for e in ex]
        types = [e.get("type", "") for e in ex]
        # routing: is the TOP hit of the expected type?
        expect_type = q.get("expect_type")
        routed_ok = None
        if expect_type and types:
            n_routed += 1
            routed_ok = (types[0] == expect_type)
            n_routed_ok += int(routed_ok)
        row = {"question": q["question"], "domain": q.get("domain"),
               "category": q.get("category", ""),
               "top_source": sources[0] if sources else None,
               "top_type": types[0] if types else None,
               "routed_ok": routed_ok}
        gt = q.get("ground_truth") or []
        if gt:
            agg["n_gt"] += 1
            r1, r3, rk = _hit(sources, gt, 1), _hit(sources, gt, 3), _hit(sources, gt, k)
            rr = _reciprocal_rank(sources, gt)
            agg["r1"] += r1; agg["r3"] += r3; agg["rk"] += rk; agg["mrr"] += rr
            row.update({"recall@1": r1, "recall@3": r3, f"recall@{k}": rk, "rr": round(rr, 3)})
        agg["n"] += 1
        rows.append(row)
    summary = {"n": agg["n"], "n_with_ground_truth": agg["n_gt"],
               "routing_checked": n_routed,
               "routing_accuracy": round(n_routed_ok / n_routed, 3) if n_routed else None}
    if agg["n_gt"]:
        g = agg["n_gt"]
        summary.update({"recall@1": round(agg["r1"] / g, 3),
                        "recall@3": round(agg["r3"] / g, 3),
                        f"recall@{k}": round(agg["rk"] / g, 3),
                        "mrr": round(agg["mrr"] / g, 3)})
    return summary, rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--domain", help="one domain (e.g. gsas-ii); default: all question sets")
    ap.add_argument("--k", type=int, default=6)
    ap.add_argument("--retrieval-mode", default="dense", choices=["dense", "hybrid"])
    ap.add_argument("--out", default="", help="write full per-question results JSON here")
    args = ap.parse_args()

    if not EVAL_DIR.exists():
        sys.exit(f"No eval question sets at {EVAL_DIR}. Add questions_<domain>.json files.")
    sets = ([EVAL_DIR / f"questions_{args.domain}.json"] if args.domain
            else sorted(EVAL_DIR.glob("questions_*.json")))
    sets = [p for p in sets if p.is_file()]
    if not sets:
        sys.exit("No matching question sets found.")

    all_out = {}
    print(f"{'domain':<18}{'n':>4}{'route':>7}{'R@1':>7}{'R@3':>7}{f'R@{args.k}':>7}{'MRR':>7}")
    print("-" * 57)
    for p in sets:
        domain = p.stem.replace("questions_", "")
        summary, rows = run_domain(p, args.k, args.retrieval_mode)
        all_out[domain] = {"summary": summary, "rows": rows}
        def g(key, pct=False):
            v = summary.get(key)
            return "  -  " if v is None else (f"{v:.2f}")
        print(f"{domain:<18}{summary['n']:>4}{g('routing_accuracy'):>7}"
              f"{g('recall@1'):>7}{g('recall@3'):>7}{g(f'recall@{args.k}'):>7}{g('mrr'):>7}")
    if args.out:
        Path(args.out).write_text(json.dumps(all_out, indent=2))
        print(f"\nFull results → {args.out}")
    print("\nroute = top-hit landed in the expected domain (your mis-routing metric).")
    print("R@k/MRR scored only on questions that carry ground_truth labels.")


if __name__ == "__main__":
    main()
