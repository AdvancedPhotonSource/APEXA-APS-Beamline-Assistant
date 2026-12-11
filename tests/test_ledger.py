

def test_numeric_ratios_are_not_paths():
    from apexa_ledger import extract_paths
    assert extract_paths("averaged as 10-frame/1.0 deg, beam 0.15/0.025 mm") == set()
    assert extract_paths("wrote out/LSHR_000045.ge3") == {"out/LSHR_000045.ge3"}
