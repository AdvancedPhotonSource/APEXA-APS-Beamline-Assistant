# Exporting results to your own computer

`export_results` (core server, module `apexa_export.py`) gets deliverables (HTML
reports, refined parameter files, manifests, figures) onto the user's own computer
("edge machine", e.g. a laptop with Box Drive), with a sha256 check on every file.

## Why pull, never push

The beamline host (copland) has no public internet and cannot open connections to a
laptop, which accepts no incoming connections. A path such as `/Users/<you>/Box/...`
exists only on the laptop, so an `rsync` to it run on the beamline host fails. The
direction that works is a **pull from the laptop over SSH**, as the **account that owns
the files**. A file written `0600` by one account cannot be read by another, so the
pull must use the owning account and bundles are always made group-readable.

APEXA never stores or uses cloud credentials. Once files land in a Box/OneDrive folder,
the laptop's sync client uploads them.

## Two modes, chosen automatically

The mode follows `apexa_remote_exec.decide_exec_host` (registry prefix, explicit
`host=`, `APEXA_FORCE_REMOTE_EXEC`), the same rule the remote MIDAS tools use.

| APEXA runs on | data is | mode | what happens |
|---|---|---|---|
| the data host | local | **stage** | files are hardlinked/copied into `<run_dir>/export_<name>_<timestamp>/` with `export_manifest.json` (relative path, size, sha256, mtime) and `SHA256SUMS`; the tool returns `pull_command` and `verify_command` for you to run on the laptop |
| the laptop | on a remote host | **pull** | a sha256 manifest is computed on the data host, each file is fetched with `remote_get` (scp) into `APEXA_EXPORT_DIR`/`dest_dir`, then re-hashed locally; each file is reported `verified`, `checksum_mismatch`, `pull_failed` or `unreadable_remote` |

Stage-mode example output (with settings below):

```bash
mkdir -p ~/'Box/beamtime-2026-3' && rsync -av -e 'ssh -J you@jumphost' \
  s1iduser@copland:/gdata/.../analysis/run_000269/export_cal_20261201-1012/ \
  ~/'Box/beamtime-2026-3/export_cal_20261201-1012'/
cd ~/'Box/beamtime-2026-3/export_cal_20261201-1012' && shasum -a 256 -c SHA256SUMS
```

A Python verify command (reads `export_manifest.json`) is returned too, for machines
without `shasum`.

## Settings (`.env`)

| variable | meaning |
|---|---|
| `APEXA_EXPORT_DIR` | destination folder on the laptop. Unset in stage mode, the command has a `<YOUR_LOCAL_EXPORT_DIR>` placeholder. Unset in pull mode, the tool refuses. `dest_dir=` overrides it for one call. |
| `APEXA_EXPORT_ROUTE` | ssh route to the data host, e.g. `-J you@jumphost`. A bare `you@jumphost` becomes `-J you@jumphost`. Unset means the laptop reaches the data host directly. |
| `APEXA_EXPORT_ACCOUNT` | `account@host` that owns the files (default: current user@hostname). In pull mode it is used as the scp target when its host matches the data host. |
| `APEXA_EXPORT_ALLOWED_ROOTS` | optional `:`-separated roots that exports may read from. |

## Guards

- A missing input path is refused (`nothing_was_run`); nothing is staged.
- Credential-like files (`.ssh/`, `.env`, `id_*`, `*.pem`, `*.key`, ...) are refused
  as inputs and skipped inside directories.
- The bundle (stage) and destination (pull) pass `apexa_data_guard.check_write_target`,
  so nothing is written into the raw `data/` tree.
- Hardlinks are used only when the source is already group-readable (a hardlink shares
  the original's permissions); otherwise the file is copied and chmodded. Modes follow
  the umask but always include group read.
- Earlier `export_*` folders inside a run directory are not re-exported.

## Limitations

- In pull mode the SSH route comes from the laptop's `~/.ssh/config` (ProxyJump), as for
  every other remote APEXA tool; `APEXA_EXPORT_ROUTE` is used only in the stage-mode
  command. Key-based SSH is required (BatchMode).
- Pull mode needs `python3` on the data host (for the manifest) and copies one file per
  scp call, capped at 2000 files per export. For large trees, stage on the data host
  and run the returned rsync command.
- A hardlinked file changes if its original is rewritten in place; re-run the verify
  command after pulling, and export again if results change.
- If APEXA runs on the laptop and the data is also local, the tool stages a bundle
  beside the data (it cannot tell a laptop from a data host).
