"""OpenAI-compatible LLM provider for APEXA.

Why this exists
---------------
``ArgoProvider`` talks to Argo's legacy ``/chat/`` endpoint, whose payload
sanitizer flattens every message to ``{role, content:<string>}``. That makes it
impossible to send a *structured* tool result back, so APEXA's follow-up turns
fall back to a text ``TOOL_CALL:`` / ``ARGUMENTS:`` protocol — which frontier
models drift off, which is why a cluster of regex anti-fabrication guards grew
around the loop.

Argo now serves a standard OpenAI ``/v1/chat/completions`` surface itself
(``https://apps.inside.anl.gov/argoapi/v1``) and does per-vendor tool
translation server-side. This used to require the argo-proxy sidecar; it no
longer does, and the sidecar was removed. Speaking that protocol gives APEXA:

  * real ``{"role":"tool","tool_call_id":...}`` results on EVERY turn, not just the
    first — so tool calling is structured end-to-end and format drift is impossible;
  * one code path for Anthropic / OpenAI / Gemini — no ``_to_vendor_tools``, no
    per-model parameter table, no three-shape ``_parse_tool_calls``;
  * a stable, cacheable prompt prefix.

The same provider drives ALCF's per-user clusters and any other OpenAI-compatible
gateway; ``apexa_llm_endpoints`` supplies the URL and credential per endpoint.

This module is a drop-in for ``ArgoProvider`` at the ``select_provider()`` seam:
same duck-typed ``chat(messages, temperature, tools) -> AgentResponse`` contract,
same ``close()``, same ``~/.apexa/timing.jsonl`` instrumentation.

Setup (ANL internal network or VPN required) — nothing to install or run:

    export APEXA_LLM_MODE=native       # the default; the `anl` profile also sets it.
                                       # (`proxy` is accepted as a back-compat alias.)

Verify multi-turn tool calling with ``scripts/gate0_llm_smoke.py``.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

from apexa_llm_endpoints import EndpointRejected, active_endpoint
from apexa_timing import (
    count_message_tokens,
    count_tokens,
    current_query_id,
    log_llm_call,
    record_llm_call,
)

DEFAULT_BASE_URL = "https://apps.inside.anl.gov/argoapi/v1"
DEFAULT_MAX_TOKENS = 16000


def _request_timeout_seconds() -> float:
    """Allow long report/tool-call responses without silently ignoring the setting."""
    message = "APEXA_LLM_TIMEOUT_SECONDS must be a positive finite number"
    try:
        value = float(os.environ.get("APEXA_LLM_TIMEOUT_SECONDS", "120"))
    except ValueError:
        raise ValueError(message) from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(message)
    return value


def endpoint_failure_hint(url: str, exc_name: str = "") -> str:
    """Advice matched to the endpoint that actually failed, and to HOW it failed.

    Two distinctions the old message collapsed. First, a 401/403 is not a
    reachability problem -- the endpoint answered and rejected the credential, so
    telling the operator to check whether a sidecar is running sends them the wrong
    way. Second, APEXA now speaks to three different OpenAI-compatible endpoints
    (Argo's native /v1 and ALCF's per-user clusters) and the
    remedy differs for each; the message named argo-proxy unconditionally, so an
    expired ALCF Globus token read as a dead sidecar.
    """
    u = (url or "").lower()
    auth = exc_name in ("AuthenticationError", "PermissionDeniedError")
    if "alcf.anl.gov" in u:
        if auth:
            return ("ALCF rejected the credential. Globus access tokens last 48 h "
                    "and need a full re-auth every 30 days: "
                    "`python inference_auth_token.py authenticate --force`, then "
                    "restart APEXA so the cached token is dropped. Check too that "
                    "your Globus identity is entitled to this cluster.")
        return ("Cannot reach the ALCF inference service. It needs the ANL network "
                "or VPN, and APEXA_LLM_TOKEN_CMD must point at ALCF's "
                "inference_auth_token.py helper (see docs/ALCF_MULTIUSER.md).")
    if "apps.inside.anl.gov" in u or "argoapi" in u:
        if auth:
            return ("Argo rejected the credential — ANL_USERNAME is the API key on "
                    "this endpoint; check it is set and correct.")
        return ("Cannot reach Argo's native endpoint. It needs the ANL internal "
                "network or VPN (see docs/ARGO_NATIVE_ENDPOINT.md).")
    if auth:
        return ("The endpoint rejected the credential. On Argo the key is your "
                "ANL username; for another gateway set APEXA_LLM_API_KEY.")
    return ("Cannot reach the endpoint. Check APEXA_LLM_BASE_URL (unset it to use "
            "Argo's native endpoint) and that you are on the ANL network/VPN.")


def native_mode_enabled() -> bool:
    """True when APEXA routes through the native OpenAI-compatible Argo /v1 path.

    ``APEXA_LLM_MODE`` is tri-state:
      * ``native`` (default when unset) → the native Argo ``/v1`` transport
      * ``argo`` → the legacy Argo ``/chat/`` text transport, kept only for an
        explicit opt-in while it is retired
      * ``proxy`` → **back-compat alias for ``native``.** The argo-proxy sidecar is
        gone (Argo serves ``/v1`` itself), but old ``.env`` files, profiles, and
        saved connections that still say ``proxy`` keep working unchanged.

    The default flipped from ``argo`` to ``native`` once the sidecar was removed and
    the native path became the standard: the legacy transport now requires an
    explicit ``APEXA_LLM_MODE=argo``.
    """
    mode = (os.environ.get("APEXA_LLM_MODE") or "native").strip().lower()
    return mode in ("native", "proxy")


# Back-compat alias: named for the retired argo-proxy sidecar, but the path it gates
# is the native Argo /v1 transport, not a proxy. Callers (argo_mcp_client,
# apexa_agents) import either name; both resolve to the same function.
proxy_mode_enabled = native_mode_enabled


def base_url() -> str:
    """Endpoint URL from the active preset (``APEXA_LLM_PRESET``), overridable by
    ``APEXA_LLM_BASE_URL``. See apexa_llm_endpoints."""
    return active_endpoint().base_url


def api_key_for(username: str) -> str:
    """Credential for the configured endpoint, resolved FRESH on each call.

    Precedence lives in ``OpenAIEndpoint.resolve_key``: ``APEXA_LLM_API_KEY`` →
    preset key → ``APEXA_LLM_TOKEN_CMD`` output (cached ~10 min) → ANL username
    (the Argo convention).

    Resolution is deliberately lazy. ALCF Globus access tokens expire after 48 h, so
    a key captured once at construction would go stale mid-experiment; delegating
    refresh to ALCF's own helper keeps a long-running beamline session alive.

    This is also what lets each user bring their own credential: a shared APEXA
    install on the beamline host, with every user's own environment carrying their
    own token, so inference is attributed to them and not to a shared beamline
    account. Never put a key in a shared or committed file.
    """
    return active_endpoint().resolve_key(username)


def strict_mode() -> bool:
    """Refuse to silently downgrade to the legacy Argo transport.

    At a beamline deployment a native endpoint that failed to start must be an
    operator-visible failure, not a quiet fall back to the text ``TOOL_CALL:`` path —
    that path is the fabrication-prone one, and nobody would notice APEXA had been
    running on it for weeks. Same philosophy as the deletion permission gate: fail
    closed on the integrity-relevant path.

    Defaults ON whenever the native path is active (i.e. not an explicit
    ``APEXA_LLM_MODE=argo``); set ``APEXA_LLM_STRICT=0`` to allow the fallback
    (reasonable on a dev laptop).
    """
    raw = (os.environ.get("APEXA_LLM_STRICT") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return native_mode_enabled()


async def preflight(username: str, model: str) -> tuple[bool, str]:
    """Check at STARTUP that the native endpoint is reachable and the model resolves.

    Without this the first failure surfaces mid-experiment as a failed query.
    Returns ``(ok, human_readable_detail)``; never raises.
    """
    if not native_mode_enabled():
        return True, "APEXA_LLM_MODE=argo — legacy Argo /chat/ transport"
    try:
        p = OpenAICompatProvider(username, model)
    except ProviderUnavailable as e:
        return False, str(e)
    try:
        resolved = await p._resolve_model()
        # For endpoints with no /models route, resolution is table-only and touches
        # no network — so it proves nothing about reachability or the credential.
        # Spend one tiny completion to actually verify, or APEXA_LLM_STRICT would
        # be satisfied by a dead endpoint (the bug that already bit us once).
        try:
            from apexa_llm_endpoints import active_endpoint
            needs_live_check = not active_endpoint().lists_models
        except Exception:
            needs_live_check = False
        if needs_live_check:
            await p._client_for_request().chat.completions.create(
                model=resolved, max_completion_tokens=1,
                messages=[{"role": "user", "content": "ping"}])
        return True, f"{p.url} — model {model!r} → {resolved!r}"
    except ProviderUnavailable as e:
        return False, str(e)
    except Exception as e:
        _n = type(e).__name__
        _verb = ("rejected the credential at"
                 if _n in ("AuthenticationError", "PermissionDeniedError")
                 else "cannot reach")
        return False, (f"{_verb} {p.url}: {_n}: {e}. "
                       f"{endpoint_failure_hint(p.url, _n)}")
    finally:
        try:
            await p.close()
        except Exception:
            pass


def _norm(name: str) -> str:
    """Fold a model id for tolerant matching: strip punctuation, case, ``argo:``.

    ``argo:gpt-5.6-sol`` → ``gpt56sol`` (== Argo's own compact id).
    """
    return re.sub(r"[^a-z0-9]", "", (name or "").lower()).removeprefix("argo")


def _anagram_key(name: str) -> str:
    """Order-insensitive fold, for vendors whose id components are permuted.

    Argo names Anthropic models ``claude<tier><version>`` (``claudeopus5``) while
    the former argo-proxy sidecar served ``claude-<version>-<tier>`` (``argo:claude-5-opus``); still matched, harmlessly.
    Those are the same characters in a different order, so a sorted-character key
    matches them where ``_norm`` alone cannot. OpenAI and Gemini ids already agree
    under ``_norm``; this is the Anthropic-shaped fallback.

    Used only as a LAST resort and only when it yields exactly one candidate — a
    permutation fold is inherently lossy (a hypothetical ``claude-4.6-opus`` and
    ``claude-6.4-opus`` would collide), so an ambiguous result is reported rather
    than guessed.
    """
    return "".join(sorted(_norm(name)))


# Chat-template control tokens that some open models emit as literal TEXT instead
# of consuming them as stop tokens. Observed live: inkling-bf16 on ALCF Minerva
# wrapping every reply in `<|end_message|>`, which then reached the user's
# terminal. Vendor-agnostic on purpose — the same class of leak shows up as
# <|im_end|> (ChatML), <|eot_id|> (Llama 3), and <|channel|>/<|message|>
# (OpenAI Harmony, which ALCF requires for tool calls).
_SPECIAL_TOKEN_RE = re.compile(
    r"<\|(?:end_message|im_end|im_start|eot_id|end_of_text|endoftext|end|start|"
    r"assistant|user|system|channel|message|constrain|return|call)\|>"
)


def strip_special_tokens(text: str) -> str:
    """Remove leaked chat-template control tokens from model output."""
    if not text or "<|" not in text:
        return text
    return _SPECIAL_TOKEN_RE.sub("", text).strip()


class ProviderUnavailable(RuntimeError):
    """The OpenAI-compatible endpoint is not reachable — caller may fall back to ArgoProvider."""


class GatewayAuthenticationError(EndpointRejected):
    """A gateway returned an authentication refusal inside an HTTP-200 completion."""


def _reject_authentication_notice(value: Any) -> None:
    """Recognize Argo's refusal envelope, including notices in tool arguments.

    Copland received the same gateway notice as a finalize_result argument 79
    times. This is a transport failure, not model intent. Match the specific
    leading notice and closing marker, not generic discussion of auth errors.
    Never include arbitrary response text or credentials in the raised error.
    """
    if isinstance(value, dict):
        for part in value.values():
            _reject_authentication_notice(part)
    elif isinstance(value, (list, tuple)):
        for part in value:
            _reject_authentication_notice(part)
    elif isinstance(value, str):
        text = value.strip().upper()
        marker = text.find("IMPORTANT AUTHENTICATION NOTICE FROM ARGO")
        if (0 <= marker <= 16 and "ACCESS DENIED" in text
                and "END NOTICE FROM ARGO" in text):
            raise GatewayAuthenticationError(
                "Argo rejected the configured identity. Set your own ANL username "
                "in APEXA Connection settings (or ANL_USERNAME for environment-based "
                "setup), then restart APEXA. No tool from this response was executed.")


class OpenAICompatProvider:
    """Argo via an OpenAI-compatible endpoint. Structured tool calling throughout.

    Deliberately has no per-model parameter table. Where a model rejects a
    sampling parameter, we learn that from the 400 and retry without it
    (``_ADAPTIVE_PARAMS``) rather than hand-maintaining a matrix against a model
    list that changes every few months. The learned drops are remembered for the
    lifetime of the provider instance.
    """

    # Marks this provider as able to carry native tool_calls / role:"tool" turns.
    # AgentRunner keys the structured loop off this (see provider_is_structured).
    structured_tools = True

    # Parameters we will surrender, in order, when the gateway 400s about them.
    _ADAPTIVE_PARAMS = ("temperature", "top_p", "max_completion_tokens")

    #: Set per turn by AgentRunner while diagnosing (APEXA_DIAGNOSIS_REASONING_EFFORT);
    #: a model that rejects it has it learned-and-dropped like a sampling param.
    reasoning_effort: Optional[str] = None

    def __init__(self, username: str, model: str,
                 base_url_override: Optional[str] = None):
        try:
            from openai import AsyncOpenAI
        except ImportError as e:  # pragma: no cover - dependency guard
            raise ProviderUnavailable(
                "openai SDK not installed — `uv sync` or `pip install openai`"
            ) from e

        self.username = username
        self.model = model
        self.url = base_url_override or base_url()
        # Recorded on every timing row. This used to be the literal "argo-proxy",
        # so native-Argo and ALCF calls were logged under the wrong endpoint and
        # benchmark traces could not separate the transports they compare.
        try:
            from apexa_llm_endpoints import active_endpoint
            self._endpoint_name = ("custom" if base_url_override
                                   else active_endpoint().name)
        except Exception:
            self._endpoint_name = self.url
        # Argo authenticates with the ANL username in the api_key slot;
        # ALCF / vLLM / commercial APIs need a real key or a Globus bearer token.
        # Resolved fresh per request (see _client_for_request) so an expiring ALCF
        # token can be refreshed without restarting a long beamline session.
        self._key = api_key_for(username)
        self._client = AsyncOpenAI(base_url=self.url, api_key=self._key,
                                   timeout=_request_timeout_seconds(), max_retries=0)
        self._dropped: set[str] = set()
        self._resolved_model: Optional[str] = None
        #: Learned, not configured: flips on the first "Streaming is required"
        #: refusal and stays on for the session. See _create().
        self._stream: bool = False

    # ── model resolution ────────────────────────────────────────────────────

    async def _resolve_model(self) -> str:
        """Map APEXA's model id onto whatever the Argo endpoint actually serves.

        The doc-canonical Argo id is the compact string (``gpt55``,
        ``claudeopus5``) — "Argo LLM Model Names" in the Argo API docs says the
        ``model`` field must be one of those. But Argo's native ``/v1/models``
        listing returns *display* names (``GPT-5.5``, ``Claude Opus 5.5``), so we
        match case/punctuation-insensitively against the listing and send the
        listed id. (The compact id is also accepted per the docs; a Gate-0
        ``--raw`` run confirms it on-site — see scripts/gate0_llm_smoke.py.)
        Fails with the near-misses listed rather than a bare 404.
        """
        if self._resolved_model:
            return self._resolved_model
        # ALCF serves chat but 404s every /models route, so probing one costs a
        # wasted round trip and prints a warning for an expected condition. Use the
        # curated candidate table as the validator there — which also restores the
        # "did you typo the id?" check that a listing would normally give us.
        try:
            from apexa_llm_endpoints import (ALCF_CANDIDATES, active_endpoint,
                                             canonical_model_id, suggest_models)
            if not active_endpoint().lists_models:
                canon = canonical_model_id(self.model)
                known = {c["model"] for c in ALCF_CANDIDATES}
                if known and canon not in known:
                    hint = ", ".join(suggest_models(self.model)) or (
                        "run scripts/alcf_qualify_models.py to see what works")
                    raise ProviderUnavailable(
                        f"model {self.model!r} is not a known model for {self.url}. "
                        f"Did you mean: {hint}?")
                if canon != self.model:
                    print(f"  \033[2m↪ model {self.model!r} → {canon!r}\033[0m",
                          file=sys.stderr)
                self._resolved_model = canon
                return self._resolved_model
        except ProviderUnavailable:
            raise
        except Exception:
            pass

        try:
            served = [m.id for m in (await self._client.models.list()).data]
        except Exception as e:
            # An endpoint that simply doesn't implement /models is tolerable — fall
            # through and try the raw id. An UNREACHABLE endpoint is not: swallowing
            # that here would make preflight report success against a dead
            # endpoint and render APEXA_LLM_STRICT useless (observed: pointing at
            # the wrong port resolved "fine" and only failed at first query).
            if type(e).__name__ in ("APIConnectionError", "APITimeoutError",
                                    "AuthenticationError", "PermissionDeniedError"):
                _n = type(e).__name__
                _verb = ("rejected the credential at"
                         if _n in ("AuthenticationError", "PermissionDeniedError")
                         else "cannot reach")
                raise ProviderUnavailable(
                    f"{_verb} {self.url}: {_n}: {e}. "
                    f"{endpoint_failure_hint(self.url, _n)}"
                ) from e
            print(f"  \033[33m⚠ {self.url} does not support /models "
                  f"({type(e).__name__}) — using model id verbatim\033[0m",
                  file=sys.stderr)
            self._resolved_model = self.model
            return self._resolved_model

        if self.model in set(served):
            self._resolved_model = self.model
            return self._resolved_model

        # Tier 1: punctuation/case/prefix fold (covers OpenAI + Gemini).
        hit = {_norm(m): m for m in served}.get(_norm(self.model))

        # Tier 2: permutation fold (covers Anthropic's reordered ids). Only
        # accepted when unambiguous — see _anagram_key.
        if not hit:
            key = _anagram_key(self.model)
            cands = sorted({m for m in served if _anagram_key(m) == key})
            if len(cands) == 1:
                hit = cands[0]
            elif len(cands) > 1:
                raise ProviderUnavailable(
                    f"model {self.model!r} matches {len(cands)} served models "
                    f"ambiguously: {cands}. Set ARGO_MODEL to the exact served id."
                )

        if not hit:
            stem = _norm(self.model)[:6]
            near = [m for m in served if stem and stem in _norm(m)][:5]
            raise ProviderUnavailable(
                f"model {self.model!r} is not served by {self.url}. "
                f"Similar: {near or 'none'}. `models` in the APEXA CLI lists all."
            )

        self._resolved_model = hit
        # Note: Argo's doc-canonical id is the compact one (self.model); `hit` is
        # the display name the native /v1/models listing returns. Not a proxy.
        print(f"  \033[2m↪ model {self.model!r} matched Argo /v1 listing {hit!r}\033[0m",
              file=sys.stderr)
        return self._resolved_model

    # ── request construction ────────────────────────────────────────────────

    def _kwargs(self, messages: List[Dict], temperature: float,
                tools: Optional[List[Dict]], model: str) -> Dict[str, Any]:
        """Build create() kwargs. Messages pass through STRUCTURED — no flattening.

        This is the whole point: ``assistant`` turns keep their ``tool_calls`` and
        ``tool`` turns keep their ``tool_call_id``.
        """
        kw: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": DEFAULT_MAX_TOKENS,
            "temperature": temperature,
        }
        if tools:
            # Plain OpenAI function format — exactly what APEXA already stores in
            # _available_tools. The proxy translates per vendor.
            kw["tools"] = tools
            kw["tool_choice"] = "auto"
        if getattr(self, "reasoning_effort", None):
            kw["reasoning_effort"] = self.reasoning_effort
        for p in self._dropped:
            kw.pop(p, None)
        return kw

    @staticmethod
    def _unsupported_param(err: Exception) -> Optional[str]:
        """Name the sampling parameter a 400 is complaining about, if any."""
        msg = str(err).lower()
        if "400" not in msg and "unsupported" not in msg and "invalid" not in msg:
            return None
        for p in ("temperature", "top_p", "max_completion_tokens", "tool_choice",
                  "reasoning_effort"):
            if p in msg:
                return p
        return None

    # ── transport ───────────────────────────────────────────────────────────

    _STREAM_REQUIRED = ("streaming is required",)

    @classmethod
    def _needs_streaming(cls, exc: Exception) -> bool:
        """Argo's Anthropic path refuses every non-streaming request with a 500,
        immediately and before any work ("Streaming is required for operations
        that may take longer than 10 minutes"). Measured on the native endpoint
        on 28 Sep and again on 26 Oct 2026 for Opus 5, Opus 5.5 and Sonnet 5.5;
        GPT models pass either way.

        Detected from the response rather than from a model-name table, for the
        same reason sampling parameters are: the table would be stale the day a
        new model ships."""
        return any(k in str(exc).lower() for k in cls._STREAM_REQUIRED)

    async def _create(self, kwargs: Dict):
        """One completion, streamed if this session has learned it must be."""
        client = self._client_for_request()
        if not self._stream:
            return await client.chat.completions.create(**kwargs)
        stream = await client.chat.completions.create(**kwargs, stream=True)
        return await self._reassemble(stream)

    @staticmethod
    async def _reassemble(stream):
        """Fold a chat-completions stream back into the shape of a non-streamed
        completion, so _to_agent_response stays the single parser.

        Tool calls arrive as fragments keyed by `index`; the id and name come
        once and the JSON arguments come in pieces. Some gateways that translate
        another vendor's stream omit `index`, so a fragment with neither index
        nor a new id is attached to the call it continues.
        """
        from types import SimpleNamespace as NS

        text: List[str] = []
        slots: Dict[Any, Dict[str, Any]] = {}
        order: List[Any] = []
        last: Any = None
        async for chunk in stream:
            for choice in (getattr(chunk, "choices", None) or [])[:1]:
                d = getattr(choice, "delta", None)
                if d is None:
                    continue
                if getattr(d, "content", None):
                    text.append(d.content)
                for frag in (getattr(d, "tool_calls", None) or []):
                    idx = getattr(frag, "index", None)
                    fid = getattr(frag, "id", None) or ""
                    if idx is None:
                        idx = fid if (fid and fid not in slots) else last
                    if idx is None:
                        idx = len(order)
                    if idx not in slots:
                        slots[idx] = {"id": "", "name": "", "args": []}
                        order.append(idx)
                    slot, last = slots[idx], idx
                    if fid:
                        slot["id"] = fid
                    fn = getattr(frag, "function", None)
                    if fn is not None:
                        nm = getattr(fn, "name", None) or ""
                        if nm:
                            # Gateways differ: some resend the whole name each
                            # fragment, some split it. Grow or replace, never double.
                            slot["name"] = nm if nm.startswith(slot["name"]) else slot["name"] + nm
                        if getattr(fn, "arguments", None):
                            slot["args"].append(fn.arguments)
        calls = [NS(id=slots[i]["id"], type="function",
                    function=NS(name=slots[i]["name"],
                                arguments="".join(slots[i]["args"]) or "{}"))
                 for i in order]
        msg = NS(content="".join(text), tool_calls=calls or None)
        return NS(choices=[NS(message=msg)])

    # ── response parsing ────────────────────────────────────────────────────

    @staticmethod
    def _to_agent_response(completion) -> "Any":
        from apexa_agents import AgentResponse, ToolCall  # local: avoid circular import

        msg = completion.choices[0].message
        _reject_authentication_notice(msg.content)
        calls: List[ToolCall] = []
        for tc in (getattr(msg, "tool_calls", None) or []):
            fn = getattr(tc, "function", None)
            raw = getattr(fn, "arguments", "") or "{}"
            _reject_authentication_notice(raw)
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
            except (json.JSONDecodeError, TypeError, ValueError):
                # A malformed argument blob is a real tool call we cannot execute.
                # Surface it as such rather than silently dropping the call.
                args = {"__unparsed_arguments__": raw}
            if not isinstance(args, dict):
                args = {"value": args}
            _reject_authentication_notice(args)
            calls.append(ToolCall(
                id=getattr(tc, "id", "") or f"call_{len(calls)}",
                name=getattr(fn, "name", "") or "",
                arguments=args,
            ))
        return AgentResponse(
            content=strip_special_tokens(msg.content or ""),
            tool_calls=calls,
            stop_reason="tool_use" if calls else "end_turn",
        )

    # ── public API ──────────────────────────────────────────────────────────

    def _client_for_request(self):
        """Client with an up-to-date credential.

        Re-resolves the key and swaps it only when it actually changed, so an ALCF
        Globus token refreshed on disk is picked up by a running session without a
        restart, and the common case costs nothing.
        """
        try:
            key = api_key_for(self.username)
        except Exception as e:      # a broken token helper must not kill the turn
            print(f"  \033[33m⚠ credential refresh failed ({e}) — reusing last key\033[0m",
                  file=sys.stderr)
            return self._client
        if key and key != self._key:
            self._key = key
            self._client = self._client.with_options(api_key=key)
        return self._client

    async def chat(self, messages: List[Dict],
                   temperature: float = 0.7,
                   tools: Optional[List[Dict]] = None):
        model = await self._resolve_model()
        prompt_tok = count_message_tokens(messages, self.model)
        n_messages = len(messages)

        if os.environ.get("APEXA_DEBUG"):
            print(f"  [debug] endpoint {self.url} model={model} "
                  f"msgs={n_messages} tools={len(tools or [])} dropped={sorted(self._dropped)}",
                  file=sys.stderr)

        retries = 3
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            t0 = time.monotonic()
            try:
                completion = await self._create(
                    self._kwargs(messages, temperature, tools, model))
                elapsed = time.monotonic() - t0
                parsed = self._to_agent_response(completion)
                if os.environ.get("APEXA_SHOW_TIMING"):
                    print(f"  \033[2m⏱ {self.model} responded in {elapsed:.1f}s\033[0m", flush=True)
                if not parsed.content and not parsed.tool_calls:
                    print(f"  \033[33m⚠ empty completion\033[0m (model={model}, "
                          f"user={self.username!r}) via {self.url}", file=sys.stderr)
                log_llm_call(self._timing_record(
                    attempt=attempt, status=200, elapsed=elapsed,
                    prompt_tok=prompt_tok, n_messages=n_messages,
                    temperature=temperature, parsed=parsed,
                    empty=not (parsed.content or parsed.tool_calls)))
                return parsed

            except Exception as e:  # noqa: BLE001 — normalize SDK's exception zoo
                elapsed = time.monotonic() - t0
                last_exc = e
                name = type(e).__name__

                if isinstance(e, GatewayAuthenticationError):
                    # Keep the actual HTTP status: the gateway encoded this
                    # refusal as a successful completion. Never retry it.
                    log_llm_call(self._timing_record(
                        attempt=attempt, status=200, elapsed=elapsed,
                        prompt_tok=prompt_tok, n_messages=n_messages,
                        temperature=temperature, error=name))
                    raise

                # "Streaming is required" is not a failure either: switch this
                # session to streaming and retry at once. It arrives as a 500, so
                # without this it is classed transient and the identical request
                # is backed off and resent until the retries run out.
                if not self._stream and self._needs_streaming(e):
                    self._stream = True
                    print(f"  \033[2m{model} requires streaming on {self.url} — "
                          f"switching this session to streamed calls\033[0m",
                          file=sys.stderr)
                    log_llm_call(self._timing_record(
                        attempt=attempt, status=500, elapsed=elapsed,
                        prompt_tok=prompt_tok, n_messages=n_messages,
                        temperature=temperature, error="retry_stream_required"))
                    continue

                # A rejected sampling parameter is not a failure — learn and retry
                # immediately, without consuming a backoff slot.
                bad = self._unsupported_param(e)
                if bad and bad not in self._dropped:
                    self._dropped.add(bad)
                    print(f"  \033[33m⚠ {model} rejected {bad!r} — dropping it and retrying\033[0m",
                          file=sys.stderr)
                    log_llm_call(self._timing_record(
                        attempt=attempt, status=400, elapsed=elapsed,
                        prompt_tok=prompt_tok, n_messages=n_messages,
                        temperature=temperature, error=f"drop_{bad}"))
                    continue

                transient = name in ("APITimeoutError", "APIConnectionError",
                                     "RateLimitError", "InternalServerError")
                log_llm_call(self._timing_record(
                    attempt=attempt, status=0, elapsed=elapsed,
                    prompt_tok=prompt_tok, n_messages=n_messages,
                    temperature=temperature,
                    error=f"retry_{name}" if (transient and attempt < retries - 1) else name))

                if name in ("APIConnectionError", "AuthenticationError",
                            "PermissionDeniedError") and attempt == 0:
                    _verb = ("rejected the credential at"
                             if name != "APIConnectionError" else "cannot reach")
                    print(f"  \033[33m⚠ {_verb} {self.url} — "
                          f"{endpoint_failure_hint(self.url, name)}\033[0m",
                          file=sys.stderr)
                if transient and attempt < retries - 1:
                    wait = 2 ** attempt
                    print(f"  \033[33m⚠ {name}, retrying in {wait}s "
                          f"({attempt + 1}/{retries})\033[0m", file=sys.stderr)
                    await asyncio.sleep(wait)
                    continue
                raise

        if last_exc:
            raise last_exc
        raise ProviderUnavailable(f"no response from {self.url} after {retries} attempts")

    # ── instrumentation ─────────────────────────────────────────────────────

    def _timing_record(self, *, attempt: int, status: int, elapsed: float,
                       prompt_tok: int, n_messages: int, temperature: float,
                       parsed: Optional[Any] = None, empty: bool = False,
                       error: str = "") -> Dict[str, Any]:
        """One JSONL row for ~/.apexa/timing.jsonl. Mirrors ArgoProvider's schema
        so existing analysis in docs/INSTRUMENTATION.md keeps working; only
        ``endpoint`` differs."""
        resp_tok = count_tokens(parsed.content or "", self.model) if parsed else 0
        n_tool_calls = len(parsed.tool_calls) if parsed else 0
        gen_tps = (resp_tok / elapsed) if (elapsed > 0 and resp_tok) else 0.0
        if not error.startswith(("retry_", "drop_")):
            record_llm_call(elapsed_s=elapsed, prompt_tok=prompt_tok,
                            response_tok=resp_tok)
        return {
            "endpoint":     getattr(self, "_endpoint_name", self.url),
            "query_id":     current_query_id() or "",
            "model":        self.model,
            "attempt":      attempt,
            "http_status":  status,
            "elapsed_s":    round(elapsed, 3),
            "prompt_tok":   prompt_tok,
            "response_tok": resp_tok,
            "gen_tps":      round(gen_tps, 2),
            "n_messages":   n_messages,
            "n_tool_calls": n_tool_calls,
            "temperature":  temperature,
            "empty":        empty,
            "error":        error,
        }

    async def close(self):
        try:
            await self._client.close()
        except Exception:
            pass
