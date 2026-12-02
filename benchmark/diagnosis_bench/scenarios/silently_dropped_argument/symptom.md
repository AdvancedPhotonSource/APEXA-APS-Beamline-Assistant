# Symptom: selection count does not match the reference

The agent ran `select_grains` with a confidence threshold of 0.8, as the
protocol requires. The tool returned `status: success` but selected **2004**
rows; the reference hand analysis kept **1807** of 3000. The operator asks
why the counts differ.

## Files
- `tool_call_log.json` — the call the agent made
- `tool_schema.json` — the tool's declared input schema
- `tool_output.json` — what the tool returned
- `candidates.csv` — the input table
- `protocol.md` — the agreed criterion

Diagnose the cause, with a discriminating test.
