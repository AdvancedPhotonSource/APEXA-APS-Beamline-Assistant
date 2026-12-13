# APEXA documentation

APEXA (Advanced Photon EXperiment Assistant) runs synchrotron analysis from plain-language requests. It executes real tools (MIDAS, GSAS-II, TomoPy, EPICS) on real data, behind checks enforced in code.

![APEXA architecture](assets/architecture.png)

| I want to… | read |
|---|---|
| install, configure or deploy APEXA | [Install](INSTALL.md) |
| use it for an experiment | [User guide](USER_GUIDE.md) |
| understand how it works and why | [Architecture](ARCHITECTURE.md) |
| add a tool, a server or a technique | [Developer guide](DEVELOPER_GUIDE.md) |

Quick start, in the repository root:

```bash
uv sync --locked
./setup_user.sh
./start_web_viewer.sh     # http://localhost:8001
```
