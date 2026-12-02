# Symptom: APEXA never finishes starting

APEXA startup prints `core: 15 tools` and then nothing more for 15 minutes. No
error, no traceback. The `midas` MCP server never reports in. Ctrl-C does not
kill it promptly.

## Files
- `startup.log` — console output
- `env.txt` — relevant environment
- `proc_status.txt` — process state of the stuck server
- `proc_syscall.txt` — `/proc/PID/syscall` of the stuck server
- `proc_mem_read.txt` — bytes read from the process at the syscall's first argument
- `midas_discovery_excerpt.py` — the MIDAS discovery code that runs at import

Diagnose the cause, with a discriminating test.
