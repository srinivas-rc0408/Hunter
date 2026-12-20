"""Optional LLM, through any OpenAI-compatible endpoint. Nothing needs it.

LLM_PROVIDER=auto (default) tries, per request, in this order:
  1. NVIDIA build (integrate.api.nvidia.com), if NVIDIA_API_KEYS / NVIDIA_API_KEY is set
  2. your local Ollama, if it's running (default model qwen3:4b, fits a 4 GB GPU)
  3. Gemini free tier (GEMINI_API_KEY)   4. Groq free tier (GROQ_API_KEY)
  5. none: cover letters use a factual template, unknown form questions wait for you.
A failure anywhere (bad key, rate limit, timeout, retired model) moves on to the next
key, then the next model, then the next provider. So nothing breaks when a Claude
subscription, an API key, a free tier or Ollama goes away.

Several keys per provider: NVIDIA_API_KEYS=nvapi-a,nvapi-b,nvapi-c (or NVIDIA_API_KEY,
NVIDIA_API_KEY_2, NVIDIA_API_KEY_3; the same pattern works for GEMINI_ / GROQ_). A key
that gets 401/403 is skipped for the rest of the run; one that gets 429 rests 60 s.

Model IDs get retired (Gemini 2.0 Flash: Jun 2026; Groq Llama 3.3 70B: Aug 2026), so the
model is checked against the provider's live /models list and swapped for the best current
equivalent automatically. Override with NVIDIA_MODEL / OLLAMA_MODEL / GEMINI_MODEL / GROQ_MODEL.
Pin one provider: LLM_PROVIDER=nvidia|ollama|gemini|groq|openai|none (+ LLM_MODEL, LLM_API_KEY,
LLM_BASE_URL for any other OpenAI-compatible endpoint).

Reasoning models' <think>…</think> blocks are stripped from replies.
"""
from __future__ import annotations

import re
import time

import requests

from .config import env


# ── memory of what worked (data/llm_state.json): the model that answered last goes first ──
def _state_file():
    from .config import data_dir
    return data_dir() / "llm_state.json"


def _state() -> dict:
    import json
    try:
        return json.loads(_state_file().read_text())
    except (OSError, ValueError):
        return {}


def _remember(prov: str, model: str, ok: bool) -> None:
    import json
    st = _state()
    row = st.setdefault(prov, {})
    if ok:
        row.update(good=model, at=time.time())
    else:
        slow = row.setdefault("slow", {})
        slow[model] = time.time()
    try:
        _state_file().write_text(json.dumps(st, indent=1))
    except OSError:
        pass

def _mark_down(down: bool) -> None:
    """Every provider failed (down=True) / one answered. `hunt health` alerts after 24 h down."""
    import json
    st = _state()
    if down == ("_down_since" in st):
        return
    if down:
        st["_down_since"] = time.time()
    else:
        st.pop("_down_since", None)
    try:
        _state_file().write_text(json.dumps(st, indent=1))
    except OSError:
        pass


PRESETS = {
    "nvidia": ("https://integrate.api.nvidia.com/v1", "deepseek-ai/deepseek-v4-flash"),
    "ollama": ("http://localhost:11434/v1", "qwen3:4b"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.6-flash"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
}
CHAIN = ("nvidia", "ollama", "gemini", "groq")
KEY_ENV = {"nvidia": "NVIDIA_API_KEY", "gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY", "openai": "OPENAI_API_KEY"}
MODEL_ENV = {"nvidia": "NVIDIA_MODEL", "ollama": "OLLAMA_MODEL", "gemini": "GEMINI_MODEL", "groq": "GROQ_MODEL",
             "openai": "LLM_MODEL"}
PREFER = {   # best first; used when the configured model is gone, and for fallback models
    "nvidia": [r"^deepseek-ai/deepseek-v4-flash$", r"^qwen/qwen3-next-80b-a3b-instruct$",
               r"^moonshotai/kimi-k2-instruct$", r"^meta/llama-3\.3-70b-instruct$",
               r"^mistralai/mistral-nemotron$", r"^z-ai/glm-?5", r"^openai/gpt-oss-120b$",
               r"^nvidia/nemotron-3", r"^nvidia/llama-3\.3-nemotron-super", r"instruct",
               r"deepseek|qwen|kimi|glm|llama|mistral|nemotron|gemma|gpt-oss|minimax|step"],
    "ollama": [r"^qwen3", r"^phi4", r"^qwen", r"^llama", r"^gemma", r"^mistral", r"."],
    "gemini": [r"^gemini-\d+(\.\d+)?-flash$", r"^gemini-\d+(\.\d+)?-flash-lite$", r"flash"],
    "groq": [r"^openai/gpt-oss-120b$", r"^qwen/qwen3", r"^openai/gpt-oss-20b$", r"."],
    "openai": [r"."],
}
SKIP = ("preview", "exp", "embed", "tts", "audio", "image", "vision", "guard", "safety", "reward",
        "rerank", "translate", "pii", "jailbreak", "coder", "code", "parse", "retriever", "clip")
TIMEOUT = {"ollama": 240, "nvidia": 45}      # first Ollama call loads the model; NVIDIA free tier can queue
FALLBACK_MODELS = 2                           # extra models tried per provider before moving on

_GONE: set[str] = set()    # models that answered 404/410 this run
_PICKED: dict[str, tuple[float, dict | None]] = {}  # provider -> (expiry, model discovery result)
_DEAD: set[str] = set()     # keys refused with 401/403 this run
_REST: dict[str, float] = {}  # key -> time it may be used again (after 429)
_TURN: dict[str, int] = {}  # round-robin start per provider


# ── keys ───────────────────────────────────────────────────────────────────
def keys(prov: str) -> list[str]:
    """All keys configured for a provider, in order, without duplicates."""
    if prov == "ollama":
        return []
    pinned = (env("LLM_PROVIDER", "auto") or "auto").lower() == prov
    name = KEY_ENV.get(prov, "")
    raw = [env("LLM_API_KEY")] if pinned else []
    raw += re.split(r"[,\s]+", env(name + "S", "") or "")
    raw += [env(name)] + [env(f"{name}_{i}") for i in range(2, 10)]
    out: list[str] = []
    for k in raw:
        k = (k or "").strip()
        if k and k not in out:
            out.append(k)
    return out


def mask(key: str | None) -> str:
    return "none" if not key else (key[:6] + "…" + key[-4:] if len(key) > 12 else "…" + key[-2:])


def _usable(prov: str) -> list[str]:
    ks = [k for k in keys(prov) if k not in _DEAD]
    if not ks:
        return []
    i = _TURN.get(prov, 0) % len(ks)
    ks = ks[i:] + ks[:i]                       # spread load across keys
    now = time.time()
    return [k for k in ks if _REST.get(k, 0) <= now]   # all resting → [] → next provider


# ── models ─────────────────────────────────────────────────────────────────
def _get_models(base: str, key: str | None, timeout: float = 8) -> tuple[int, list[str] | None]:
    try:
        r = requests.get(base.rstrip("/") + "/models", timeout=timeout,
                         headers={"Authorization": f"Bearer {key}"} if key else {})
        if r.status_code >= 400:
            return r.status_code, None
        return 200, [str(m.get("id", "")).removeprefix("models/") for m in r.json().get("data", [])]
    except (requests.RequestException, ValueError, AttributeError):
        return 0, None


def _version(mid: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", mid)[:3])


def _ok_id(m: str) -> bool:
    low = m.lower()
    return not any(s in low for s in SKIP)


def ranked(prov: str, ids: list[str]) -> list[str]:
    """Live models in preference order (best first), chat-capable only."""
    out: list[str] = []
    for pat in PREFER.get(prov, [r"."]):
        hits = [m for m in ids if re.search(pat, m) and _ok_id(m) and m not in out]
        if prov == "gemini":
            hits.sort(key=_version, reverse=True)
        out += hits
    return out


def pick_model(prov: str, wanted: str, ids: list[str]) -> str:
    """`wanted` if the provider still serves it, else the best current equivalent."""
    if not ids or wanted in ids:
        return wanted
    r = ranked(prov, ids)
    return r[0] if r else wanted


def _resolve(prov: str, deadline: float | None = None) -> dict | None:
    """Base URL, model order and keys of a provider, or None if it can't be used now."""
    base, model = PRESETS.get(prov, PRESETS["ollama"])
    pinned = (env("LLM_PROVIDER", "auto") or "auto").lower() == prov
    base = env("LLM_BASE_URL", base) if pinned else base
    model = env(MODEL_ENV.get(prov, ""), None) or (env("LLM_MODEL", None) if pinned else None) or model
    ks = keys(prov)
    if prov != "ollama" and not ks:
        return None
    ids, good = None, []
    for k in (ks or [None]):
        remaining = 8 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            return None
        code, ids = _get_models(base, k, min(8, remaining))
        if ids is not None:
            good.append(k)
            break
        if code in (401, 403) and k:
            _DEAD.add(k)
    if ids is None:
        return None
    first = pick_model(prov, model, ids)
    order = [first] + [m for m in ranked(prov, ids) if m != first][:FALLBACK_MODELS + 2]
    pinned_model = bool(env(MODEL_ENV.get(prov, ""), None))
    st = _state().get(prov, {})
    week = time.time() - 7 * 86400
    good = st.get("good")
    if not pinned_model:
        slow = {m for m, t in (st.get("slow") or {}).items() if t > time.time() - 6 * 3600 and m != good}
        order = [m for m in order if m not in slow] + [m for m in order if m in slow]   # timed out lately → last
        if good in ids and st.get("at", 0) > week:
            order = [good] + [m for m in order if m != good]                             # answered lately → first
    return {"prov": prov, "base": base, "models": order, "ids": ids}


def chain() -> list[str]:
    prov = (env("LLM_PROVIDER", "auto") or "auto").lower()
    if prov == "none":
        return []
    return list(CHAIN) if prov == "auto" else [prov]


def _providers(only=None, deadline: float | None = None) -> list[dict]:
    """only: providers to use (the chat assistant passes ("nvidia",), so Ollama is never even probed)."""
    providers = []
    for p in chain():
        if only is not None and p not in only:
            continue
        expiry, provider = _PICKED.get(p, (0, None))
        if time.monotonic() >= expiry:
            provider = _resolve(p, deadline)
            _PICKED[p] = (time.monotonic() + (3600 if provider else 60), provider)
        if provider:
            providers.append(provider)
    return providers


def available() -> bool:
    return bool(_providers())


def status() -> list[dict]:
    """One row per provider in the chain, for `hunt doctor` / `hunt llm` (no chat calls)."""
    live = {p["prov"]: p for p in _providers()}
    rows = []
    for prov in chain():
        r = live.get(prov)
        n = len(keys(prov))
        if r:
            note = f"{len(r['ids'])} models live"
        elif prov != "ollama" and not n:
            note = f"no key ({KEY_ENV.get(prov)}S)"
        elif prov == "ollama":
            note = "not running (sudo systemctl enable --now ollama)"
        else:
            note = "keys refused or endpoint unreachable"
        rows.append({"prov": prov, "ok": bool(r), "model": r["models"][0] if r else None,
                     "fallbacks": r["models"][1:] if r else [], "keys": n,
                     "dead": sum(1 for k in keys(prov) if k in _DEAD), "note": note})
    return rows


# ── chat ───────────────────────────────────────────────────────────────────
THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def clean(text: str | None) -> str:
    """Drop reasoning blocks (<think>…</think>); an unclosed one means no answer was produced."""
    t = THINK.sub("", text or "")
    if re.search(r"<think>", t, re.I):
        t = t[:re.search(r"<think>", t, re.I).start()]
    return t.strip()


def _system_for(prov: str, model: str, system: str) -> str:
    if prov == "ollama" and model.lower().startswith("qwen3"):
        return system + "\n/no_think"         # Qwen3's switch to skip its thinking phase
    return system


def _post(p: dict, model: str, key: str | None, system: str, user: str, temperature: float,
          max_tokens: int, timeout: float | None = None, *, json_mode: bool = False) -> tuple[int, str | None]:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        r = requests.post(p["base"].rstrip("/") + "/chat/completions", headers=headers,
                          timeout=timeout or TIMEOUT.get(p["prov"], 120), json={
                              "model": model, "temperature": temperature, "max_tokens": max_tokens,
                              "stream": False,
                              "messages": [{"role": "system", "content": _system_for(p["prov"], model, system)},
                                           {"role": "user", "content": user}],
                              **({"response_format": {"type": "json_object"}} if json_mode else {})})
        if not r.ok:
            return r.status_code, None
        return 200, clean(r.json()["choices"][0]["message"].get("content"))
    except requests.Timeout:
        return 408, None
    except (requests.RequestException, KeyError, IndexError, ValueError, TypeError, AttributeError):
        return 0, None


LAST: dict = {}   # provider/model/key that answered last (shown by `hunt llm --test`)


def chat(system: str, user: str, temperature: float = 0.3, max_tokens: int = 900,
         models: list[str] | None = None, timeout: float | None = None, provs=None,
         valid=None, deadline: float | None = None, json_mode: bool = False) -> str | None:
    """Reply text, or None if every key, model and provider failed.
    models: cloud models to try first, in order (the assistant's fastest valid-JSON picks); timeout: per cloud call;
    provs: only these providers; valid(text) -> bool: a reply that fails it counts as a failure (next model).
    deadline: optional monotonic time after which no further request starts.
    json_mode: request a JSON object from the API; valid still checks the response."""
    if deadline is not None and time.monotonic() >= deadline:
        return None
    providers = _providers(provs, deadline)
    for p in providers:
        prov = p["prov"]
        order = p["models"]
        if models and prov != "ollama":
            preferred = [m for m in models if m in p["ids"] and m not in _GONE]
            if preferred:
                fallback = [m for m in order if m not in preferred and m not in _GONE]
                order = preferred + fallback[:1]
        for model in [m for m in order if m not in _GONE]:
            ks = _usable(prov) if prov != "ollama" else [None]
            if prov != "ollama" and not ks:
                break                                   # every key dead or resting: next provider
            next_model = False
            for k in ks:
                call_timeout = timeout if prov != "ollama" else None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    call_timeout = min(call_timeout or TIMEOUT.get(prov, 120), remaining)
                code, text = _post(p, model, k, system, user, temperature, max_tokens, call_timeout,
                                   **({"json_mode": True} if json_mode else {}))
                if code == 200 and text and valid and not valid(text):
                    code = 0                            # answered, but not what was asked for: next model
                if code == 200 and text:
                    _TURN[prov] = _TURN.get(prov, 0) + 1
                    LAST.update(prov=prov, model=model, key=mask(k))
                    if prov != "ollama":
                        _remember(prov, model, True)
                    _mark_down(False)
                    return text
                if code in (401, 403) and k:
                    _DEAD.add(k)                        # bad / revoked key: skip it from now on
                    continue
                if code == 429 and k:
                    _REST[k] = time.time() + 60         # rate-limited: rest this key, try the next
                    continue
                if code == 408 and prov != "ollama":
                    _remember(prov, model, False)       # queued/overloaded: try it last for 6 h
                    _TURN[prov] = _TURN.get(prov, 0) + 1   # and the next model starts on the next key
                if code in (404, 410):
                    _GONE.add(model)                    # listed but retired (410 Gone): never again this run
                next_model = True                       # 404/410 model gone, 5xx, timeout, empty reply
                break
            if not next_model and prov != "ollama" and not _usable(prov):
                break
    if providers:
        _mark_down(True)                                # configured, and nothing answered
    return None
