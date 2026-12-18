"""Google Doc logbook: a link-shared doc is read through the relay with curl,
no credential; a private doc's sign-in page falls through to the fetcher."""
import apexa_logbook as L
import apexa_remote_exec as RE

DOC = "1gKb7jVVc_mEg2sZJuvpuIywizoS2QE1uahwYfay2y90"
TEXT = "2026-12-17 18:02 aligned sample\n2026-12-17 19:15 CeO2 sfhv ome0 collected\n"


def test_link_shared_doc_read_without_credential(monkeypatch):
    calls = []

    def fake(host, cmd, timeout=0, remote_dir=None):
        calls.append(cmd)
        return {"success": True, "ssh_failed": False, "stdout": TEXT, "stderr": ""}

    monkeypatch.setattr(RE, "remote_run", fake)
    src = L.resolve_logbook_source(
        f"https://docs.google.com/document/u/0/d/{DOC}/mobilebasic")
    r = src.read(5)
    assert r.error in (None, "") and len(r.entries) >= 1
    assert len(calls) == 1 and "export?format=txt" in calls[0] and "curl" in calls[0]


def test_private_doc_falls_through_to_fetcher(monkeypatch):
    calls = []

    def fake(host, cmd, timeout=0, remote_dir=None):
        calls.append(cmd)
        if "curl" in cmd:
            return {"success": True, "ssh_failed": False,
                    "stdout": "<!DOCTYPE html><html>Sign in</html>", "stderr": ""}
        return {"success": False, "ssh_failed": False, "stdout": "",
                "stderr": "No Google credential on this relay."}

    monkeypatch.setattr(RE, "remote_run", fake)
    r = L.resolve_logbook_source(f"gdoc:{DOC}").read(5)
    assert len(calls) == 2 and "gdoc_fetch" in calls[1]
    assert "credential" in (r.error or "") and not r.entries
