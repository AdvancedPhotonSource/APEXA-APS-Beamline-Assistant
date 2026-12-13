<img src="frontend/public/apexa-logo.svg" width="384" height="112" alt="APEXA — Advanced Photon EXperiment Assistant">

# APEXA

**APEXA (Advanced Photon EXperiment Assistant)** runs synchrotron analysis for you from plain-language requests. You ask: "calibrate this CeO₂ frame at 61.332 keV", "integrate last night's series", "is this sample powder or grain-resolved?". APEXA runs the real tools (MIDAS, GSAS-II, TomoPy, EPICS) on the real data and shows you what came out.

An LLM chooses what to do. Every action goes through one checkpoint, where rules enforced in code decide whether it may run:
- no result is reported unless a tool actually produced it;
- deleting files, stopping processes, submitting batch jobs and writing into raw data all need your approval;
- every run is checked against the MIDAS handbooks before it starts and against its output files after it finishes.

![APEXA architecture](docs/assets/architecture.png)

## Get started

You need Python 3.13+, [`uv`](https://docs.astral.sh/uv/), and access to an LLM endpoint. At Argonne, that means the Argo gateway, which needs an ANL account and the ANL network or VPN.

```bash
git clone https://github.com/AdvancedPhotonSource/APEXA-APS-Beamline-Assistant.git
cd APEXA-APS-Beamline-Assistant
uv sync --locked          # install the pinned dependencies
./setup_user.sh           # choose the LLM, find MIDAS, write .env
./start_web_viewer.sh     # open http://localhost:8001
```

Then try a first request:

> List the files in /path/to/my/data and tell me what kind of measurement they are.

Other ways to run it:

| | command |
|---|---|
| Terminal (CLI) | `./start_beamline_assistant.sh` |
| Desktop window | `./start_desktop_ui.sh` (Windows: `start_desktop_ui.bat`) |
| Windows setup | `.\docs\setup_user.ps1`, then see [Install: Windows](docs/INSTALL.md#windows) |

On a beamline host without internet access, or to point APEXA at an existing MIDAS install, read [docs/INSTALL.md](docs/INSTALL.md) before the first run.

## Documentation

| I want to… | read |
|---|---|
| install, configure or deploy APEXA | [docs/INSTALL.md](docs/INSTALL.md) |
| use it for an experiment | [docs/USER_GUIDE.md](docs/USER_GUIDE.md) |
| understand how it works and why | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| add a tool, a server or a technique | [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) |
| see what changed | [CHANGELOG.md](CHANGELOG.md) |

## What it covers

Calibration and integration · detector masks · FF-, NF- and PF-HEDM · forward simulation · sample classification (powder, grain-resolved or textured) and measurement planning · powder refinement with GSAS-II · tomography · in-situ synthesis series · beamline motors and alignment · batch jobs on shared clusters (PBS, Slurm, ALCF) · self-contained HTML run reports. The [user guide](docs/USER_GUIDE.md#workflows) has one section per workflow.

## Citation

If you use APEXA, please cite the paper. GitHub's "Cite this repository" button reads [CITATION.cff](CITATION.cff).

```bibtex
@inproceedings{apexa_sc26,
  title     = {{APEXA: Execution-Integrity Enforcement for Multi-Agent LLM
               Automation of Synchrotron Data Reduction}},
  author    = {Tripathi, Pawan K. and Sharma, Hemant and Chuang, Andrew
               and Cherukara, Mathew J.},
  booktitle = {4th Annual Trillion Parameter Workshop (TPW), SC'26 Workshops},
  address   = {Chicago, IL, USA},
  year      = {2026},
  eprint    = {2609.24165},
  archivePrefix = {arXiv},
  url       = {https://arxiv.org/abs/2609.24165}
}
```

## Credits and license

Developed at the Advanced Photon Source, Argonne National Laboratory. Built on [MIDAS](https://github.com/marinerhemant/MIDAS) (Hemant Sharma), the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), [uv](https://github.com/astral-sh/uv) and Argonne's Argo gateway.

Copyright (c) 2024-2026 UChicago Argonne, LLC. See [LICENSE](LICENSE).
