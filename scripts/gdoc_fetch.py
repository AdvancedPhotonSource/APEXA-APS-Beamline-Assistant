#!/usr/bin/env python3
"""Fetch a Google Doc as plain text — runs on an INTERNET-CAPABLE relay host.

APEXA's beamline host (copland) is air-gapped and cannot reach googleapis.com. It
SSHes to a relay that can (chiltepin) and runs THIS script there:

    ssh chiltepin 'python3 scripts/gdoc_fetch.py --doc-id <id>'

The doc's text goes to STDOUT (consumed by GoogleDocViaHostLogbookSource and parsed
by apexa_logbook.parse_entries). Every failure goes to STDERR with an actionable
reason and a non-zero exit — the caller surfaces it verbatim and NEVER fabricates a
logbook. No credential is read from a repo file; see --help for how auth is located.

Auth (first that works):
  1. GOOGLE_APPLICATION_CREDENTIALS  → a service-account JSON on the relay.
     Share the logbook Doc/folder with that service account's client_email.
  2. APEXA_GDOC_TOKEN                 → path to an OAuth token.json (user creds).
Scope needed: https://www.googleapis.com/auth/documents.readonly
             (+ drive.readonly if you resolve docs by name later).

This script has NO repo imports — it is a standalone leaf so it can be copied to a
relay that does not have the full APEXA checkout.
"""
from __future__ import annotations

import argparse
import os
import sys


def _die(msg: str, code: int = 2) -> "None":
    print(msg, file=sys.stderr)
    sys.exit(code)


def _credentials():
    """Locate a read-only Google credential on the relay, or fail closed."""
    scopes = ["https://www.googleapis.com/auth/documents.readonly"]
    sa = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    tok = os.environ.get("APEXA_GDOC_TOKEN", "").strip()
    if sa:
        if not os.path.isfile(sa):
            _die(f"GOOGLE_APPLICATION_CREDENTIALS points at a missing file: {sa}")
        try:
            from google.oauth2 import service_account  # type: ignore
        except ImportError:
            _die("google-auth not installed on the relay. Install with:\n"
                 "  pip install google-api-python-client google-auth")
        return service_account.Credentials.from_service_account_file(sa, scopes=scopes)
    if tok:
        if not os.path.isfile(tok):
            _die(f"APEXA_GDOC_TOKEN points at a missing file: {tok}")
        try:
            from google.oauth2.credentials import Credentials  # type: ignore
        except ImportError:
            _die("google-auth not installed on the relay. Install with:\n"
                 "  pip install google-api-python-client google-auth")
        return Credentials.from_authorized_user_file(tok, scopes)
    _die("No Google credential on this relay. Set GOOGLE_APPLICATION_CREDENTIALS to a "
         "service-account JSON (and share the logbook Doc with its client_email), or "
         "APEXA_GDOC_TOKEN to an OAuth token.json. See scripts/gdoc_fetch.py --help.")


def _doc_to_text(doc: dict) -> str:
    """Flatten a Docs API document body to plain text, preserving paragraph breaks
    and table cell text (logbooks often use tables for the header block)."""
    out = []

    def emit_elements(elements):
        for el in elements or []:
            para = el.get("paragraph")
            if para:
                line = "".join(
                    (pe.get("textRun") or {}).get("content", "")
                    for pe in para.get("elements", []))
                out.append(line.rstrip("\n"))
            table = el.get("table")
            if table:
                for row in table.get("tableRows", []):
                    cells = []
                    for cell in row.get("tableCells", []):
                        ctext = "".join(
                            (pe.get("textRun") or {}).get("content", "")
                            for ce in cell.get("content", [])
                            for pe in (ce.get("paragraph") or {}).get("elements", []))
                        ctext = ctext.strip()
                        if ctext:
                            cells.append(ctext)
                    if cells:
                        out.append("  ".join(cells))
            toc = el.get("tableOfContents")
            if toc:
                emit_elements(toc.get("content"))

    emit_elements((doc.get("body") or {}).get("content"))
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--doc-id", required=True, help="Google Doc id (the /document/d/<id> part)")
    args = ap.parse_args()

    creds = _credentials()
    try:
        from googleapiclient.discovery import build  # type: ignore
    except ImportError:
        _die("google-api-python-client not installed on the relay. Install with:\n"
             "  pip install google-api-python-client google-auth")
    try:
        service = build("docs", "v1", credentials=creds, cache_discovery=False)
        doc = service.documents().get(documentId=args.doc_id).execute()
    except Exception as e:  # noqa: BLE001 — surface the real API error to the caller
        name = type(e).__name__
        hint = ""
        if "404" in str(e) or "notFound" in str(e):
            hint = ("\nThe doc id was not found or is not shared with this credential. "
                    "Share the Doc with the service account's client_email.")
        elif "403" in str(e) or "PERMISSION" in str(e).upper():
            hint = ("\nPermission denied. Share the Doc with the credential and ensure "
                    "the documents.readonly scope is granted.")
        _die(f"Google Docs API error ({name}): {e}{hint}")

    text = _doc_to_text(doc)
    if not text.strip():
        _die(f"Doc {args.doc_id} fetched but contained no readable text.", code=3)
    sys.stdout.write(text)


if __name__ == "__main__":
    main()
