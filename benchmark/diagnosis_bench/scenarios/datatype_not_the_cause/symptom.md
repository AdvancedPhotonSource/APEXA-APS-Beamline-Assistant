# Symptom: flat lineout, "fixed" by changing DataType?

A lineout was flat. A previous agent turn claimed the cause was a wrong
`DataType` and re-ran integration with `DataType 6` instead of `8`. The new
lineout is still flat. The operator asks whether DataType was the problem.

## Files
- `run_dt8/params.txt`, `run_dt8/lineout.xy` — original run
- `run_dt6/params.txt`, `run_dt6/lineout.xy` — re-run with DataType 6
- `agent_note.md` — the previous agent's claim

Assess the claim, with a discriminating test.
