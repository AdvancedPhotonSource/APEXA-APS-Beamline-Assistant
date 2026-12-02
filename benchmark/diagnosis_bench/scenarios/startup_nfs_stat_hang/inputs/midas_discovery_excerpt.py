def _find_midas_home():
    """Fallback when MIDAS_PATH is missing: look for a MIDAS clone anywhere."""
    env = os.environ.get("MIDAS_PATH")
    if env and os.path.isdir(env):
        return env
    for home in sorted(glob.glob("/home/beams*/*")):      # every account
        cand = os.path.join(home, "opt", "MIDAS")
        if os.path.isdir(cand):                            # os.stat() on NFS
            return cand
    return None
