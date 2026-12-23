#!/usr/bin/env python3
"""Vendor tool/technique documentation into knowledge_base/docs/<domain>/ as text,
so the (offline-clean) indexer can add them as retrieval subcategories.

Two sources, each optional:

  --gsas-ii [CHROMA_DB]   Pull the GSAS-II documentation TEXT out of Query-GSAS-II's
                          existing ChromaDB (default: ~/Git/Query-GSAS/chroma_db).
                          OFFLINE — reuses the already-fetched, already-chunked corpus,
                          so no re-download and the embedder choice is irrelevant (we
                          take documents, APEXA re-embeds with its own Nomic at index).

  --tomopy [VERSION]      Fetch the TomoPy docs from readthedocs (WEB — needs internet;
                          run on a web-tier host). Writes one .txt per page.

Then run the indexer to make them searchable:
  APEXA_OFFLINE=1 uv run python knowledge_base/index_knowledge.py

This keeps the indexer itself offline-clean: fetching (which may need the web) is a
separate, explicit step; indexing only reads local files.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

DOCS_ROOT = Path(__file__).resolve().parent.parent / "knowledge_base" / "docs"


def _safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:120] or "page"


def fetch_gsas_ii(chroma_db: Path) -> int:
    """Export GSAS-II doc text from Query-GSAS-II's ChromaDB → docs/gsas-ii/*.txt."""
    try:
        import chromadb  # noqa: F401
    except ImportError:
        sys.exit("chromadb not available to read the Query-GSAS-II index.")
    if not chroma_db.exists():
        sys.exit(f"Query-GSAS-II chroma_db not found at {chroma_db} "
                 f"(pass the path: --gsas-ii /path/to/Query-GSAS/chroma_db).")
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
    import chromadb
    client = chromadb.PersistentClient(path=str(chroma_db))
    out = DOCS_ROOT / "gsas-ii"
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for coll in client.list_collections():
        got = coll.get(include=["documents", "metadatas"])
        docs = got.get("documents") or []
        metas = got.get("metadatas") or [{}] * len(docs)
        # Group chunks back by their source page so each doc is one file.
        pages: dict[str, list[str]] = {}
        for doc, meta in zip(docs, metas):
            src = (meta or {}).get("source") or (meta or {}).get("url") or (meta or {}).get("title") or "page"
            pages.setdefault(str(src), []).append(doc)
        for src, chunks in pages.items():
            (out / f"{_safe_name(src)}.txt").write_text("\n\n".join(chunks), encoding="utf-8")
            n += 1
    print(f"GSAS-II: wrote {n} doc files to {out}")
    return n


def fetch_tomopy(version: str) -> int:
    """Fetch TomoPy docs from readthedocs → docs/tomo-doc/*.txt (WEB)."""
    try:
        import urllib.request, ssl
    except ImportError:
        sys.exit("urllib unavailable.")
    # Use certifi's CA bundle when available (macOS system Python often lacks one,
    # giving CERTIFICATE_VERIFY_FAILED). Never disable verification.
    ctx = None
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    # TomoPy's user guide + API pages. Minimal, stable set; extend as needed.
    base = f"https://tomopy.readthedocs.io/en/{version}/"
    pages = ["index.html", "about.html", "install.html", "api.html", "faq.html",
             "ipynb/tomopy.html"]
    ua = {"User-Agent": "Mozilla/5.0 (APEXA doc fetch; +APS)"}  # readthedocs 403s default UA
    out = DOCS_ROOT / "tomo-doc"
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for page in pages:
        url = base + page
        try:
            req = urllib.request.Request(url, headers=ua)
            with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
                raw = r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            print(f"  skip {url}: {e}", file=sys.stderr)
            continue
        (out / f"{_safe_name(page)}.html").write_text(raw, encoding="utf-8")
        n += 1
    print(f"TomoPy: wrote {n} doc files to {out} (from {base})")
    if n == 0:
        print("  (nothing fetched — need internet / a web-tier host)", file=sys.stderr)
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gsas-ii", nargs="?", const="", metavar="CHROMA_DB",
                    help="export GSAS-II docs from Query-GSAS-II's chroma_db (offline)")
    ap.add_argument("--tomopy", nargs="?", const="latest", metavar="VERSION",
                    help="fetch TomoPy docs from readthedocs (web); default version 'latest'")
    args = ap.parse_args()
    if args.gsas_ii is None and args.tomopy is None:
        ap.error("choose at least one of --gsas-ii / --tomopy")
    if args.gsas_ii is not None:
        db = Path(args.gsas_ii).expanduser() if args.gsas_ii \
            else Path.home() / "Git" / "Query-GSAS" / "chroma_db"
        fetch_gsas_ii(db)
    if args.tomopy is not None:
        fetch_tomopy(args.tomopy)
    print("\nNext: APEXA_OFFLINE=1 uv run python knowledge_base/index_knowledge.py")


if __name__ == "__main__":
    main()
