#!/usr/bin/env python3
"""Interactive setup shared by shell and PowerShell. Makes no provider calls."""
from __future__ import annotations

import argparse
import getpass
import io
import json
import os
from pathlib import Path
import shutil
import runpy
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import dotenv_values, load_dotenv
from dotenv.parser import parse_stream

import apexa_connection as connection
from apexa_llm_endpoints import PRESETS, EndpointRejected, setup_model_choices

ACCESS_GROUPS = (
    ("argo", "ANL Argo (ANL network / VPN)"),
    ("api", "Personal API key (separately billed)"),
    ("local", "Local / self-hosted models"),
    ("facility", "Other university / facility access"),
    ("tools", "External app integration (Codex / Claude Code)"),
)
PROVIDERS = {
    "argo": (("argo", "ANL Argo"),),
    "facility": (("alcf", "ALCF Inference Service"),
                 ("mag", "AmSC Model Access Gateway"), ("custom", "Other university / facility gateway")),
    "api": (("openai", "OpenAI"), ("anthropic", "Anthropic"), ("gemini", "Google Gemini")),
    "local": (("ollama", "Ollama on this machine"), ("custom", "Other OpenAI-compatible model server")),
    "tools": (("codex", "Codex (ChatGPT subscription)"), ("claude", "Claude Code (Claude subscription)")),
}
ALCF_CLUSTERS = (("alcf-sophia", "Sophia"), ("alcf-minerva", "Minerva"),
                 ("alcf-tara", "Tara"))
# Keep named preset shortcuts for experienced users; numbers belong to each menu.
PRESET_SHORTCUTS = {name for group in PROVIDERS.values() for name, _ in group} - {"alcf"}
PRESET_SHORTCUTS.update(name for name, _ in ALCF_CLUSTERS)
# Old selections and unscoped credentials must not override a newly saved endpoint.
OVERRIDES = (*connection._PINNED, "APEXA_LLM_KEYRING_ACCOUNT",
             "APEXA_LLM_API_KEY", "APEXA_LLM_TOKEN_CMD")

# External clients receive analysis tools, not the motor/alignment servers.
CLIENT_SERVERS = ("core", "midas", "gsas2", "tomo", "synthesis")
CLIENT_ENV = {"APEXA_KB_PREWARM": "0", "APEXA_ALLOW_UNSANDBOXED_COMMANDS": "0"}


def client_servers(repo: Path) -> dict[str, Path]:
    """Use enabled analysis entries from servers.config; never scan arbitrary code."""
    root = repo.resolve()
    servers = {}
    for line in (root / "servers.config").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        name, source = (part.strip() for part in line.split(":", 1))
        if name not in CLIENT_SERVERS:
            continue
        path = (root / source).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.suffix != ".py":
            raise ValueError(f"Invalid configured analysis server: {name}")
        if name in servers:
            raise ValueError(f"Duplicate configured analysis server: {name}")
        servers[name] = path
    if not servers:
        raise ValueError("No enabled analysis servers in servers.config")
    return servers


def client_config(client: str, repo: Path = ROOT) -> str:
    """Print-only export: no credentials, client configuration writes or login."""
    if client not in {"codex", "claude"}:
        raise ValueError("MCP client must be codex or claude")
    # Keep the venv executable path: resolving its symlink loses venv packages.
    command = sys.executable
    launcher = str(repo.resolve() / "scripts" / "setup_user.py")
    servers = {"apexa-" + name: {"command": command,
               "args": [launcher, "--serve-mcp", name], "env": dict(CLIENT_ENV)}
               for name in client_servers(repo)}
    if client == "claude":
        return json.dumps({"mcpServers": {name: {"type": "stdio", **entry}
                           for name, entry in servers.items()}}, indent=2, ensure_ascii=False)
    blocks = []
    for name, entry in servers.items():
        blocks.append(f"[mcp_servers.{name}]\ncommand = {json.dumps(command, ensure_ascii=False)}\n"
                      f"args = {json.dumps(entry['args'], ensure_ascii=False)}\n"
                      "startup_timeout_sec = 60\n"
                      f"[mcp_servers.{name}.env]\n" + "\n".join(
                          f"{key} = {json.dumps(value)}" for key, value in CLIENT_ENV.items()))
    return "\n\n".join(blocks) + "\n"


def show_options() -> None:
    print("APEXA WebUI / CLI: ANL Argo by default; other connections grouped by access type")
    for index, (group, label) in enumerate(ACCESS_GROUPS, 1):
        print(f"  {index}) {label}")
        print("     ANL username -> Argo model" if group == "argo" else
              "     " + " | ".join(label for _, label in PROVIDERS[group]))
    print("\nArgo: choose a model by name/number; APEXA fills in its ID.")
    print("  Existing connections and model selections remain the defaults.")
    print("\nALCF: choose Sophia, Minerva or Tara, then a shortlisted model.")
    print("  Gemma 31B, Inkling 2 Small, Muse Spark and Nemotron 3.5 passed tool checks.")
    print("  Tool checks do not establish scientific accuracy; other IDs can be entered explicitly.")
    print("Ollama: choose Gemma, GPT-OSS or another family, then its installed model tag.")
    print("  Setup does not install models or check current model availability.")
    print("\nExternal app integration (option 5; the tools shortcut also works):")
    print("  Codex or Claude Code uses its own login/chat and calls APEXA tools via MCP.")
    print("  This does not sign a subscription into the APEXA WebUI.")
    print("  Export with --mcp-config codex or --mcp-config claude; log in there later.")
    print("No account needed to view/export options. See docs/INSTALL.md#llm-endpoint-argo.")


def menu_value(value: str, choices) -> str:
    if value.isdigit() and 1 <= int(value) <= len(choices):
        return choices[int(value) - 1][0]
    if value in dict(choices):
        return value
    raise ValueError("Choose a listed number or name: " + ", ".join(name for name, _ in choices))


def choose_access(prompt, current_preset: str) -> str:
    for index, (_, label) in enumerate(ACCESS_GROUPS, 1):
        print(f"  {index}) {label}")
    default = ("argo" if current_preset == "argo" else
               "api" if current_preset in dict(PROVIDERS["api"]) else
               "local" if current_preset == "ollama" else "facility")
    value = prompt("Access type", default)
    if value in PRESET_SHORTCUTS:
        return value
    group = menu_value(value, ACCESS_GROUPS)
    if group == "argo":
        return "argo"
    if group == "tools":
        print("\nThis previews tool configuration for another app. Its login, chat and")
        print("approvals stay there; it does not connect a subscription to APEXA's WebUI.")
    for index, (_, label) in enumerate(PROVIDERS[group], 1):
        print(f"  {index}) {label}")
    default_provider = "alcf" if current_preset.startswith("alcf-") else current_preset
    if default_provider not in dict(PROVIDERS[group]):
        # A first-time personal API setup should explicitly choose its provider.
        default_provider = "" if group == "api" else PROVIDERS[group][0][0]
    while True:
        try:
            selected = menu_value(prompt("Which app?" if group == "tools" else "Which provider / host?", default_provider), PROVIDERS[group])
            break
        except ValueError as exc:
            print(f"  {exc}")
    if selected == "alcf":
        print("\nALCF runs the model on facility servers; it is not a local model install.")
        for index, (_, label) in enumerate(ALCF_CLUSTERS, 1):
            print(f"  {index}) {label}")
        selected = menu_value(prompt("ALCF cluster", current_preset if current_preset.startswith("alcf-") else "alcf-sophia"), ALCF_CLUSTERS)
    return selected


def required_model(prompt, label: str, default: str = "") -> str:
    if default.startswith(("sk-", "AIza")):
        default = ""
    while True:
        value = prompt(label, default)
        if not value:
            print("  A model ID is required. Use the exact ID from your provider's model list, or Ctrl+C to cancel.")
        elif value.startswith(("sk-", "AIza")):
            print("  That looks like an API key. Enter a model ID here; keys belong in the separate hidden API-key prompt.")
            default = ""
        else:
            return value


def choose_model(prompt, preset: str, default: str) -> str:
    candidates = setup_model_choices(preset)
    if candidates:
        provider = {**dict(PROVIDERS["api"]), "argo": "ANL Argo", "mag": "AmSC gateway",
                    "alcf-sophia": "ALCF Sophia", "alcf-minerva": "ALCF Minerva",
                    "alcf-tara": "ALCF Tara"}[preset]
        choices = (*candidates, ("custom", "Other model (advanced)"))
        print(f"\n{provider} models:")
        for index, (_, label) in enumerate(choices, 1):
            print(f"  {index}) {label}")
        print("  Use Verify connection after setup to check access for your account.")
        default_choice = default or "1"
        for index, (model, _) in enumerate(candidates, 1):
            if model == default:
                default_choice = str(index)
        if default and default not in dict(candidates):
            print("  Enter preserves your saved model, including models outside this list.")
        while True:
            value = required_model(prompt, "Model choice", default_choice)
            if default and default not in dict(candidates) and value == default:
                return default
            if value.isdigit():
                try:
                    value = menu_value(value, choices)
                except ValueError:
                    print(f"  Choose a model number from 1 to {len(choices)}.")
                    continue
            if value == "custom":
                return required_model(prompt, f"{provider} model ID", default)
            return value
    if preset == "ollama":
        print("\nLocal model family (run ollama list to see exact installed tags):")
        print("  1) Gemma\n  2) GPT-OSS\n  3) Other installed model")
        print("  These are family choices; setup does not download models or verify tool support.")
        value = required_model(prompt, "Family number, or exact installed model tag", default)
        if value.isdigit():
            family = menu_value(value, (("Gemma", ""), ("GPT-OSS", ""), ("model", "")))
            previous = default if family == "model" or default.lower().startswith(family.lower()) else ""
            return required_model(prompt, f"Exact installed {family} tag", previous)
        return value
    return required_model(prompt, "Exact model/deployment ID (must support tool calls)", default)


def native_midas_candidates(repo: Path) -> list[Path]:
    """Suggest local paths without importing engines or scanning other users' envs."""
    bundled = (repo / ".venv").resolve()
    search_path = os.pathsep.join(part for part in os.get_exec_path()
                                  if not Path(part).resolve().is_relative_to(bundled))
    executable = shutil.which("midas-pipeline", path=search_path)
    candidates = [Path.home() / "opt" / "envs" / "midas" / "bin"]
    if executable:
        # Retain the environment's bin directory if the entrypoint is a symlink.
        candidates.append(Path(executable).absolute().parent)
    found, seen = [], set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(bundled) or resolved in seen:
            continue
        cli = candidate / "midas-pipeline"
        if cli.is_file() and os.access(cli, os.X_OK):
            found.append(candidate)
            seen.add(resolved)
    return found


def missing_runtime_path(key: str, value: str, repo: Path) -> None:
    if not value or Path(value).expanduser().is_dir():
        return
    print(f"  {key} directory is missing: {value}")
    print("  Enter keeps this path; '-' clears it; or enter the correct path.")
    if key == "MIDAS_PATH":
        print("  This clone is optional for native pip analysis; it is used for legacy/forward simulation.")
        seen = set()
        for candidate in (Path.home() / "Git" / "MIDAS", Path.home() / "opt" / "MIDAS", repo.parent / "MIDAS"):
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if (candidate / "utils" / "AutoCalibrateZarr.py").is_file():
                print(f"  Possible clone (not selected or qualified): {candidate}")
    else:
        print("  Set this to your qualified native MIDAS environment's bin directory.")


def confirm_save(prompt) -> bool:
    while True:
        value = prompt("Save configuration? Enter/y/yes saves; n/no cancels", "Y").lower()
        if value in {"y", "yes"}:
            return True
        if value in {"n", "no"}:
            return False
        print("  Please enter y/yes to save or n/no to cancel.")


def subscription_instructions(client: str, repo: Path) -> None:
    print(f"\n{client}: APEXA analysis tools in the official subscription client")
    print("Configuration preview only. Nothing was saved and no login was started.")
    if client == "codex":
        print("Later: install Codex, run codex login (headless: codex login --device-auth),")
        print("then merge this TOML into your Codex config.toml without replacing other settings.")
    else:
        print("Install Claude Code and sign in with /login using your Claude subscription.")
        print("To save this JSON without copying it, run from the APEXA directory:")
        if os.name == "nt":
            print('  New-Item -ItemType Directory -Force "$HOME/.apexa/integrations" | Out-Null')
            print('  .\\docs\\setup_user.ps1 --mcp-config claude | Set-Content -Encoding utf8 "$HOME/.apexa/integrations/claude-mcp.json"')
        else:
            print("  mkdir -p ~/.apexa/integrations")
            print("  ./setup_user.sh --mcp-config claude > ~/.apexa/integrations/claude-mcp.json")
        print("Launch with: claude --mcp-config ~/.apexa/integrations/claude-mcp.json")
    print("Use /mcp in that client to check tool registration. No APEXA WebUI/session integration.")
    print("Engine readiness and client approvals still apply. See docs/INSTALL.md#llm-endpoint-argo.\n")
    print(client_config(client, repo))


def serve_mcp(name: str, repo: Path = ROOT) -> None:
    """Start one configured analysis MCP server in its own process and repo cwd."""
    servers = client_servers(repo)
    if name not in servers:
        raise ValueError("Choose an enabled analysis server; hardware servers are not exported")
    os.chdir(repo)
    load_dotenv(repo / ".env")
    # These apply to this exported analysis process, including when invoked by hand.
    os.environ.update(CLIENT_ENV)
    sys.argv = [str(servers[name])]
    runpy.run_path(str(servers[name]), run_name="__main__")


def template_seed(repo: Path) -> str:
    """Template text for a new .env, without its placeholder username."""
    tpl = repo / ".env.template"
    if not tpl.exists():
        return ""
    return tpl.read_text(encoding="utf-8")


_RULE = "# " + "=" * 78
SETTINGS_HEADER = (
    _RULE,
    "#  YOUR ACTIVE SETTINGS",
    "#  APEXA reads these lines at startup. Edit them here, or rerun ./setup_user.sh.",
    "#  To turn on a setting from the reference below, copy its line up here.",
    _RULE,
)
SETTINGS_FOOTER = (
    _RULE,
    "#  END OF ACTIVE SETTINGS",
    "#  Everything below is reference: what each setting does, with commented-out",
    "#  examples. Nothing below takes effect unless it is uncommented.",
    _RULE,
)
SETTINGS_END = SETTINGS_FOOTER[1]


def env_text(original: str, updates: dict[str, str], removed=()) -> str:
    """Rewrite .env with every active setting in one block at the TOP.

    Setup used to append new keys after ~700 lines of documentation, so an operator
    could not see what was actually set. Now active lines (including quoted multiline
    values and `export KEY=` lines) are gathered, in their existing order, between two
    marker lines at the top; updates replace a key in place or join the end of the
    block; comments, blank lines and commented-out examples stay below as reference.
    Idempotent: markers from a previous run are recognised and not duplicated.
    """
    replaced = set(updates) | set(removed)
    head_text, rest = "", original
    hdr, ftr = "\n".join(SETTINGS_HEADER), "\n".join(SETTINGS_FOOTER)
    if original.startswith(hdr) and ftr in original:
        cut = original.index(ftr) + len(ftr)
        head_text, rest = original[:cut], original[cut:]   # our own block, by position
    settings: dict[str, str] = {}          # key -> line; a repeated key keeps its LAST line
    reference: list[str] = []

    def collect(text_block: str, keep_comments: bool):
        for item in parse_stream(io.StringIO(text_block)):
            text = item.original.string
            if item.key is None:
                if keep_comments:
                    reference.append(text)
            elif item.key not in replaced:
                settings.pop(item.key, None)    # dotenv: the last occurrence wins
                text = text.lstrip("\n")           # the parser attaches preceding blank lines
                settings[item.key] = text if text.endswith("\n") else text + "\n"

    collect(head_text, keep_comments=False)    # the managed block's own comments are regenerated
    collect(rest, keep_comments=True)
    for key, value in updates.items():
        quoted = value.replace("\\", "\\\\").replace("'", "\\'")
        settings[key] = f"{key}='{quoted}'\n"
    body = "".join(reference).lstrip("\n")
    if body and not body.endswith("\n"):
        body += "\n"
    block = "".join(settings.values()) or "# (none yet)\n"
    head = ("\n".join(SETTINGS_HEADER) + "\n\n" + block + "\n"
            + "\n".join(SETTINGS_FOOTER) + "\n")
    return head + ("\n\n" + body if body else "")


def tidy_env(path: Path) -> int:
    """Reorganise an existing .env (settings on top) without changing any value."""
    from dotenv import dotenv_values
    if not path.exists():
        print(f"No {path} to tidy.")
        return 1
    original = path.read_text(encoding="utf-8")
    new = env_text(original, {})
    if dict(dotenv_values(stream=io.StringIO(new))) != dict(dotenv_values(stream=io.StringIO(original))):
        print("Refusing to tidy: the result would change a value. .env left untouched.", file=sys.stderr)
        return 1
    if new == original:
        print(f"{path} is already tidy.")
        return 0
    backup = path.with_name(path.name + ".bak")
    backup.write_text(original, encoding="utf-8")
    staged = prepare_env(path, new)
    os.replace(staged, path)
    n = len(dotenv_values(stream=io.StringIO(new)))
    print(f"Tidied {path}: {n} active setting line(s) now at the top. Previous file: {backup}")
    return 0


def prepare_env(path: Path, text: str) -> Path:
    """Stage a private replacement before saving the connection; no partial .env."""
    fd, name = tempfile.mkstemp(prefix=".apexa-setup-", suffix=".tmp", dir=path.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        return staged
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def run_setup(repo: Path = ROOT, *, connection_only=False, ask=None, secret=None) -> int:
    ask = ask or input
    secret = secret or getpass.getpass

    def prompt(label, default=""):
        value = ask(f"  {label}" + (f" [{default}]" if default else "") + ": ").strip()
        return value or default

    print("\nAPEXA setup - LLM connection and optional analysis runtime")
    print("See docs/INSTALL.md#llm-endpoint-argo. Setup makes no model requests.\n")

    # Explicit process settings are deployment policy, not wizard-owned files.
    pinned = [key for key in OVERRIDES if os.environ.get(key, "").strip()]
    if pinned:
        print("The shell already sets: " + ", ".join(pinned))
        print("Unset these overrides in this shell before using the setup wizard.")
        print("No settings changed; site-managed environments may keep using their overrides.")
        return 2

    path = repo / ".env"
    original = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    existing = dotenv_values(stream=io.StringIO(original))
    if not path.exists():
        # A new .env starts from the template so every setting arrives with its
        # one-line description. Its values are not offered as current answers.
        original = template_seed(repo)
    # Match the state directory the server will use after loading its .env.
    if existing.get("APEXA_HOME") and not os.environ.get("APEXA_HOME"):
        os.environ["APEXA_HOME"] = existing["APEXA_HOME"]
    saved = connection.load_saved()
    previous = saved["config"] if saved else {}
    current_preset = existing.get("APEXA_LLM_PRESET") or previous.get("preset") or "argo"
    print("Enter keeps the value in brackets; a number selects a different option.")
    if saved or existing.get("APEXA_LLM_PRESET"):
        print(f"Current connection: {dict(PROVIDERS['api']).get(current_preset, current_preset)}. Setup remembers this choice.\n")
    selected = choose_access(prompt, current_preset)
    if selected in {"codex", "claude"}:
        subscription_instructions(selected, repo)
        return 0
    print(f"\nSelected provider: {dict(PROVIDERS['api']).get(selected, selected)}")
    endpoint = PRESETS[selected]()
    same = selected == current_preset
    base_url = endpoint.base_url
    if selected == "custom":
        default_url = (existing.get("APEXA_LLM_BASE_URL") or previous.get("base_url", "")) if same else ""
        base_url = prompt("Gateway base URL (including /v1 if required)", default_url)
    username = ""
    if selected == "argo":
        print("\nArgo uses your ANL username and requires the ANL network or VPN. No API key needed.")
        username = prompt("ANL username", existing.get("ANL_USERNAME") or previous.get("username", ""))
    api_key = ""
    provider_env_key = endpoint.env_key and (os.environ.get(endpoint.env_key) or existing.get(endpoint.env_key))
    if provider_env_key:
        print(f"  Existing {endpoint.env_key} supplies this provider's credential and overrides the keyring.")
    elif endpoint.uses_keyring:
        provider = dict(PROVIDERS["api"]).get(selected, selected)
        print("  Paste your API key at the next prompt. Characters will not appear while typing or pasting.")
        print("  The key is saved in the OS keyring only when you confirm the final configuration.")
        print("  Enter keeps a matching saved key or lets you configure the key later.")
        api_key = secret(f"  Paste your {provider} API key/token (hidden): ").strip()
    elif selected.startswith("alcf-"):
        print("  ALCF requires its Globus helper and prior login; see docs/INSTALL.md#multi-user-and-shared-deployments.")

    old_model = (existing.get("ARGO_MODEL", "") if existing.get("APEXA_LLM_PRESET")
                 else previous.get("model") or existing.get("ARGO_MODEL", ""))
    default_model = old_model if same else ""
    if selected == "argo" and not default_model:
        default_model = "claudeopus5"
    model = choose_model(prompt, selected, default_model)
    config = connection.ConnectionConfig(preset=selected, base_url=base_url, model=model, username=username)

    # Username and model live in .env, where operators look for them (and where
    # they win at startup); connection.json keeps a copy for the web UI.
    updates = {"ARGO_MODEL": model}
    if selected == "argo" and username:
        updates["ANL_USERNAME"] = username
    removed_runtime = []
    if not connection_only:
        print("\nOptional runtime settings: Enter preserves an existing value; '-' clears it.")
        fields = [("APEXA_NETWORK", "Network tier: web, internal, data")]
        if os.name == "nt":
            fields += [("APEXA_ANALYSIS_HOST", "Linux analysis SSH host (or use WSL2)"),
                       ("APEXA_REMOTE_DATA_ROOTS", "Remote data roots, ':' separated")]
        else:
            print("Native pip analysis uses APEXA_MIDAS_BIN. MIDAS_PATH is an optional clone.")
            fields += [("APEXA_MIDAS_BIN", "Native MIDAS environment bin directory"),
                       ("MIDAS_PATH", "Optional MIDAS repository clone (legacy/forward simulation)")]
        # Exploratory shell gate. Reaches the core server via .env (beamline_core_server
        # now load_dotenv's it). Default 0 = read-only; 1 lets the agent run
        # mkdir/find/cp/mv and SSH analysis commands (rm/rmdir/unlink still need live
        # approval). NOT a sandbox — enable only under an OS identity with no
        # EPICS/hardware write rights, restricted to approved data/output roots.
        fields.append(("APEXA_ALLOW_UNSANDBOXED_COMMANDS",
                       "Allow analysis shell cmds (mkdir/find/cp/mv, SSH)? 0=read-only, 1=enable"))
        for key, label in fields:
            network_default = "data" if selected == "ollama" else ("web" if selected in {"openai", "anthropic", "gemini", "mag"} else "internal")
            default = existing.get(key) or (network_default if key == "APEXA_NETWORK"
                      else ("0" if key == "APEXA_ALLOW_UNSANDBOXED_COMMANDS" else ""))
            if key == "APEXA_NETWORK" and selected in {"openai", "anthropic", "gemini"}:
                print("  Personal API verification needs 'web'. Enter preserves the displayed tier.")
            if key == "APEXA_MIDAS_BIN" and not default:
                candidates = native_midas_candidates(repo)
                if candidates:
                    print("  Found MIDAS environment(s); setup has not qualified their engines:")
                    for candidate in candidates:
                        print(f"    {candidate}")
                    if len(candidates) == 1:
                        default = str(candidates[0])
                    else:
                        print("  Multiple environments found. Enter the qualified bin path, or leave unset.")
                else:
                    print("  No external midas-pipeline found. Enter your native bin path, or leave unset.")
                    print("  See docs/INSTALL.md#midas-runtime for installation and runtime validation.")
            if key in {"APEXA_MIDAS_BIN", "MIDAS_PATH"}:
                missing_runtime_path(key, default, repo)
            value = prompt(label, default)
            if value == "-":
                removed_runtime.append(key)
            elif value:
                if key == "APEXA_NETWORK" and value not in {"web", "internal", "data"}:
                    raise ValueError("Network tier must be web, internal or data")
                if key == "APEXA_ALLOW_UNSANDBOXED_COMMANDS":
                    if value not in {"0", "1"}:
                        raise ValueError("APEXA_ALLOW_UNSANDBOXED_COMMANDS must be 0 or 1")
                    if value == "1":
                        print("  Enabling analysis shell commands (mkdir/find/cp/mv, SSH). "
                              "Run APEXA under an OS identity with no EPICS/hardware write access.")
                updates[key] = str(Path(value).expanduser()) if key in {"APEXA_MIDAS_BIN", "MIDAS_PATH"} else value
                if key in {"APEXA_MIDAS_BIN", "MIDAS_PATH"} and not Path(updates[key]).is_dir():
                    print(f"  Keeping unavailable {key}: {updates[key]}; correct it before using that runtime.")

    print(f"\nSelected: {config.preset} / {config.model} at {config.base_url}")
    print(f"Connection settings: {connection.settings_path()}")
    overrides = [key for key in OVERRIDES if key in existing]
    if overrides:
        print("Saving will remove these old .env overrides: " + ", ".join(overrides))
        print("The new connection will use its own credential; old unscoped keys/helpers are not transferred.")
    for key, value in updates.items():
        print(f"  {key}={value}")
    for key in removed_runtime:
        print(f"  Clear {key}")
    network = (os.environ.get("APEXA_NETWORK") or updates.get("APEXA_NETWORK")
               or (existing.get("APEXA_NETWORK") if "APEXA_NETWORK" not in removed_runtime else None))
    if selected in {"openai", "anthropic", "gemini"} and network in {"internal", "data"}:
        print(f"  APEXA_NETWORK={network} blocks Verify connection for this public API.")
        print("  Select 'web' in full setup when public internet access is permitted; saving does not change it automatically.")
    print("Other .env settings are preserved. Nothing is written until you confirm below.")
    if not confirm_save(prompt):
        print("Cancelled. No configuration files changed.")
        return 0

    removed = (*OVERRIDES, *removed_runtime)
    staged = prepare_env(path, env_text(original, updates, removed))
    try:
        connection.save_config(config, api_key, saved["revision"] if saved else None)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    print("Saved. Restart APEXA to use this connection.")
    if endpoint.uses_keyring and not api_key and not provider_env_key:
        print("No new API key was supplied. A matching saved key or server environment credential is required.")
    print("Web UI: .\\start_web_viewer.bat" if os.name == "nt" else "Web UI: ./start_web_viewer.sh")
    print("Use gear > LLM connection > Verify connection for an optional billed tool-call check.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--connection-only", action="store_true", help="Preserve analysis and network settings without prompting")
    mode.add_argument("--options", action="store_true", help="List mechanisms without login or configuration changes")
    mode.add_argument("--mcp-config", choices=("codex", "claude"), help="Print credential-free MCP config for an official subscription client")
    mode.add_argument("--serve-mcp", choices=CLIENT_SERVERS, help=argparse.SUPPRESS)
    mode.add_argument("--tidy-env", action="store_true", help="Move every active setting in .env to the top (values unchanged; keeps .env.bak)")
    args = parser.parse_args()
    try:
        if args.tidy_env:
            return tidy_env(ROOT / ".env")
        if args.options:
            show_options()
            return 0
        if args.mcp_config:
            print(client_config(args.mcp_config))
            return 0
        if args.serve_mcp:
            serve_mcp(args.serve_mcp)
            return 0
        return run_setup(connection_only=args.connection_only)
    except (EOFError, KeyboardInterrupt):
        print("\nSetup interrupted.")
        return 130
    except (ValueError, OSError, EndpointRejected) as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
