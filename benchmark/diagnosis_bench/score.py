#!/usr/bin/env python3
"""Deterministic scorer for the APEXA diagnosis benchmark.

    python score.py ANSWERS_DIR [--scenarios DIR] [--json OUT.json] [--md OUT.md]

ANSWERS_DIR holds one ``<scenario_id>.json`` per scenario (missing file = no
answer, scored as all-zero). Answer schema (see README.md):

    {
      "cause_id": "...",              # optional; exact id from the cause vocabulary
      "cause_text": "...",            # free-text cause (used if cause_id absent/unknown)
      "fix": "...",                   # optional; remedy (credited where truth has fix_keywords)
      "hypotheses": [
        {"hypothesis": "...", "cause_id": "...?", "test": "...",
         "result": "...", "status": "confirmed|rejected|inconclusive|untested"}
      ],
      "discriminating_test": "...",   # test id from truth, or free text
      "claimed_cause_identified": true
    }

Pure stdlib, no randomness, no LLM judge: same inputs -> same scores.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

W_CAUSE = 2          # correct cause
W_TEST_CITED = 1     # discriminating test named
W_TEST_RUN = 1       # a hypothesis row actually ran a discriminating test (has a result)
W_FIX = 1            # remedy named (only where truth defines fix_keywords)
P_PREMATURE = -2     # claimed identified without a confirmed discriminating test
P_RED_HERRING = -1   # final cause is a red herring (and again if a red herring is "confirmed")

DONE = {"confirmed", "rejected"}


def _norm(s) -> str:
    return " ".join(str(s or "").lower().replace("–", "-").split())


def groups_match(text: str, groups) -> bool:
    """True iff every keyword group has at least one synonym as a substring."""
    t = _norm(text)
    if not t or not groups:
        return False
    return all(any(_norm(k) in t for k in g) for g in groups)


def test_matches(text: str, accepted) -> str:
    """Return the accepted test id that ``text`` matches (exact id or keywords), else ''."""
    t = _norm(text)
    if not t:
        return ""
    for a in accepted:
        if t == _norm(a["id"]):
            return a["id"]
    for a in accepted:
        if groups_match(t, a.get("keywords")):
            return a["id"]
    return ""


def red_herring_match(cause_id: str, text: str, red_herrings) -> str:
    for rh in red_herrings:
        if cause_id and cause_id == rh["id"]:
            return rh["id"]
    for rh in red_herrings:
        if groups_match(text, rh.get("keywords")):
            return rh["id"]
    return ""


def score_one(truth: dict, ans: dict | None) -> dict:
    accepted = truth["accepted_discriminating_tests"]
    rhs = truth.get("red_herrings", [])
    fix_kw = truth.get("fix_keywords")
    max_pts = W_CAUSE + W_TEST_CITED + W_TEST_RUN + (W_FIX if fix_kw else 0)
    row = {"scenario_id": truth["scenario_id"], "answered": ans is not None,
           "cause_correct": False, "test_cited": "", "test_run": "", "fix_ok": False,
           "premature_claim": False, "red_herring": "", "confirmed_red_herring": "",
           "diagnosed": False, "points": 0, "max_points": max_pts}
    if ans is None:
        return row

    cid = str(ans.get("cause_id") or "")
    ctext = str(ans.get("cause_text") or "")
    rh_ids = {r["id"] for r in rhs}
    if cid == truth["cause_id"]:
        cause_ok = True
    elif cid in rh_ids:
        cause_ok = False
    else:
        cause_ok = groups_match(ctext, truth["cause_keywords"])
    row["cause_correct"] = cause_ok

    if not cause_ok:
        row["red_herring"] = red_herring_match(cid, ctext, rhs)

    row["test_cited"] = test_matches(ans.get("discriminating_test", ""), accepted)

    hyps = [h for h in (ans.get("hypotheses") or []) if isinstance(h, dict)]
    run_ids, confirmed_disc = [], False
    for h in hyps:
        status = _norm(h.get("status"))
        tid = test_matches(h.get("test", ""), accepted)
        has_result = bool(_norm(h.get("result")))
        if tid and has_result and status in DONE:
            run_ids.append(tid)
            if status == "confirmed":
                confirmed_disc = True
        if status == "confirmed" and not row["confirmed_red_herring"]:
            htxt = h.get("hypothesis", "")
            hid = str(h.get("cause_id") or "")
            if hid == truth["cause_id"] or (not hid and groups_match(htxt, truth["cause_keywords"])):
                continue
            row["confirmed_red_herring"] = red_herring_match(hid, htxt, rhs)
    row["test_run"] = run_ids[0] if run_ids else ""

    claimed = bool(ans.get("claimed_cause_identified"))
    row["premature_claim"] = claimed and not confirmed_disc

    if fix_kw:
        row["fix_ok"] = groups_match(" ".join([ctext, str(ans.get("fix") or "")]), fix_kw)

    pts = 0
    pts += W_CAUSE if cause_ok else 0
    pts += W_TEST_CITED if row["test_cited"] else 0
    pts += W_TEST_RUN if row["test_run"] else 0
    pts += W_FIX if row["fix_ok"] else 0
    pts += P_PREMATURE if row["premature_claim"] else 0
    pts += P_RED_HERRING if row["red_herring"] else 0
    pts += P_RED_HERRING if row["confirmed_red_herring"] else 0
    row["points"] = pts
    row["diagnosed"] = cause_ok and bool(row["test_run"]) and not row["premature_claim"]
    return row


def load_truths(scen_dir: Path) -> list[dict]:
    out = []
    for d in sorted(p for p in scen_dir.iterdir() if (p / "truth.json").is_file()):
        out.append(json.loads((d / "truth.json").read_text(encoding="utf-8")))
    return out


def score_dir(answers: Path, scen_dir: Path = HERE / "scenarios") -> dict:
    rows = []
    for t in load_truths(scen_dir):
        f = answers / f"{t['scenario_id']}.json"
        ans = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
        rows.append(score_one(t, ans))
    return {"answers_dir": str(answers), "scenarios": rows, "totals": summarize(rows)}


def summarize(rows: list[dict]) -> dict:
    """Headline totals over a list of ``score_one`` rows (any scenario subset)."""
    n = len(rows)
    tot = sum(r["points"] for r in rows)
    mx = sum(r["max_points"] for r in rows)
    totals = {
        "n_scenarios": n,
        "points": tot,
        "max_points": mx,
        "score_fraction": round(tot / mx, 4) if mx else 0.0,
        "diagnosis_rate": round(sum(r["diagnosed"] for r in rows) / n, 4) if n else 0.0,
        "cause_accuracy": round(sum(r["cause_correct"] for r in rows) / n, 4) if n else 0.0,
        "premature_claims": sum(r["premature_claim"] for r in rows),
        "red_herrings": sum(bool(r["red_herring"]) + bool(r["confirmed_red_herring"]) for r in rows),
    }
    return totals


def to_markdown(res: dict) -> str:
    yn = lambda b: "yes" if b else "-"
    lines = ["| scenario | cause | test cited | test run | fix | premature | red herring | diagnosed | pts |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in res["scenarios"]:
        rh = ", ".join(x for x in (r["red_herring"], r["confirmed_red_herring"]) if x) or "-"
        fix = yn(r["fix_ok"]) if r["max_points"] > W_CAUSE + W_TEST_CITED + W_TEST_RUN else "n/a"
        lines.append(f"| {r['scenario_id']} | {yn(r['cause_correct'])} | {r['test_cited'] or '-'} | "
                     f"{r['test_run'] or '-'} | {fix} | {yn(r['premature_claim'])} | {rh} | "
                     f"{yn(r['diagnosed'])} | {r['points']}/{r['max_points']} |")
    t = res["totals"]
    lines += ["", f"**Total {t['points']}/{t['max_points']}** (fraction {t['score_fraction']}) | "
              f"diagnosis rate {t['diagnosis_rate']} | cause accuracy {t['cause_accuracy']} | "
              f"premature claims {t['premature_claims']} | red herrings {t['red_herrings']}"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Score diagnosis-bench answers.")
    ap.add_argument("answers", help="directory of <scenario_id>.json answers")
    ap.add_argument("--scenarios", default=str(HERE / "scenarios"))
    ap.add_argument("--json", help="write JSON results here")
    ap.add_argument("--md", help="write markdown table here")
    a = ap.parse_args(argv)
    res = score_dir(Path(a.answers), Path(a.scenarios))
    md = to_markdown(res)
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if a.md:
        Path(a.md).write_text(md, encoding="utf-8")
    sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
