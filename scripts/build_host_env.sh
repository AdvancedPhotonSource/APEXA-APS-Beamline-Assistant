#!/bin/bash
# Build APEXA's Python environments for ANOTHER host that shares this home
# directory but has no internet (e.g. a beamline workstation like ancho).
#
# Run it on a host that DOES have internet (e.g. chiltepin):
#
#     ./scripts/build_host_env.sh ancho
#     ./scripts/build_host_env.sh ancho x86_64-manylinux_2_28     # explicit platform
#
# Why: hosts that share a home directory also share the repo's .venv. One built on
# a newer OS (glibc 2.34+) holds packages and an interpreter the older host can't
# use, so `uv run` there tries to rebuild it, which needs the internet, and fails.
# This builds a separate .venv-<host> with packages for that host's platform, on a
# uv-managed Python in ~/.local/share/uv (the same path on every host sharing the
# home). start_beamline_assistant.sh picks up .venv-<host> automatically and runs
# uv offline there.
#
# It also builds a matching synthesis env (~/.apexa/envs/synth-<host>) when
# APEXA_SYNTH_PYTHON is in use; the script prints the .env line to switch to it.
#
# Platform default: x86_64-manylinux_2_28 (RHEL 8 class, glibc 2.28). Packages built
# for 2.28 also run on newer hosts, so the synth env built here works on both.
set -euo pipefail

host="${1:?usage: build_host_env.sh <host> [python-platform]}"
plat="${2:-x86_64-manylinux_2_28}"
here="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
unset VIRTUAL_ENV

echo "== Installing uv-managed Pythons (shared home: usable from $host)"
uv python install 3.13 3.12

echo "== APEXA environment: $here/.venv-$host  (platform $plat)"
cd "$here"
UV_PROJECT_ENVIRONMENT=".venv-$host" uv sync --frozen \
    --python-preference only-managed --python 3.13 --python-platform "$plat"
# SOCKS support for the Argo relay (start_beamline_assistant.sh, APEXA_ARGO_RELAY):
# hosts that need a per-host env are often the ones with no route to Argo.
uv pip install --python ".venv-$host/bin/python" --python-platform "$plat" socksio

synth="$HOME/.apexa/envs/synth-$host"
echo "== Synthesis environment: $synth"
uv venv --allow-existing --python-preference only-managed --python 3.12 "$synth"
uv pip install --python "$synth/bin/python" --python-platform "$plat" \
    gemmi lmfit "numpy>=2" scipy h5py pandas tables matplotlib deap pybaselines caproto

cat <<EOF

Done. Next:
  1. On $host:  cd $here && ./start_beamline_assistant.sh
     (it uses .venv-$host automatically and never goes to the internet)
  2. Synthesis server: in .env, set
         APEXA_SYNTH_PYTHON=$synth/bin/python
     That env is built for $plat, so it runs on $host and on this host too.
EOF
