import hashlib
import os
import time
import re
import json
from threading import Lock

from brain import learn_online_response, process_feedback_queue, think
from api import huggingface
from api import google
from api.providers import chat as provider_chat, provider_name
from core.config import USERS_DIR

_HEALTH = {}
_HEALTH_LOCK = Lock()
_REQUEST_LOCKS = {}
_REQUEST_LOCKS_GUARD = Lock()
_FAILURE_COOLDOWN = 300


def _token_fingerprint(token):
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()[:16]


def _health_key(provider, model, token):
    return f"{provider}:{model}:{_token_fingerprint(token)}"


def _available(key):
    with _HEALTH_LOCK:
        state = _HEALTH.get(key)
    return not state or time.time() - state.get("failed_at", 0) >= _FAILURE_COOLDOWN


def _mark_success(key):
    with _HEALTH_LOCK:
        _HEALTH.pop(key, None)


def _mark_failure(key, error=None):
    with _HEALTH_LOCK:
        _HEALTH[key] = {"failed_at": time.time(), "error": str(error or "")[:300]}


def _request_lock(key):
    with _REQUEST_LOCKS_GUARD:
        return _REQUEST_LOCKS.setdefault(key, Lock())


def _api_call(key, callback):
    with _request_lock(key):
        return callback()


def _ai_storage_root(settings):
    if not isinstance(settings, dict): return None
    uid = str(settings.get("user_id", "")).strip(); ai_id = str(settings.get("ai_id", "")).strip()
    if not uid or not ai_id: return None
    safe_uid = re.sub(r"[^A-Za-z0-9_-]", "", uid)[:100]; safe_ai = re.sub(r"[^A-Za-z0-9_-]", "", ai_id)[:100]
    if not safe_uid or not safe_ai: return None
    return os.path.join(USERS_DIR, safe_uid, "ais", safe_ai)


def _process_pending_feedback(settings):
    if not isinstance(settings, dict) or not settings.get("_feedback_queue"): return
    root = _ai_storage_root(settings)
    if not root: return
    os.makedirs(root, exist_ok=True)
    learning_path = os.path.join(root, "learning_replies.json")
    # These request-scoped fields must never be written into persistent AI settings.
    client_prompt = settings.pop("client_system_prompt", None)
    plugin_prompt = settings.pop("plugin_instructions", None)
    try:
        process_feedback_queue(settings, learning_path)
    finally:
        if client_prompt is not None: settings["client_system_prompt"] = client_prompt
        if plugin_prompt is not None: settings["plugin_instructions"] = plugin_prompt
    try:
        with open(os.path.join(root, "settings.json"), "w", encoding="utf-8") as f: json.dump({k: v for k, v in settings.items() if k not in ("client_system_prompt", "plugin_instructions")}, f, indent=4, ensure_ascii=False)
    except Exception as e: print("FEEDBACK SAVE ERROR:", e)


def _clean_list(values):
    if not isinstance(values, list): return []
    return [str(v or "").strip() for v in values if str(v or "").strip()]


def _persona_settings(settings):
    source = settings if isinstance(settings, dict) else {}; config = source.get("config") if isinstance(source.get("config"), dict) else {}; persona = dict(source)
    for key, default in (("ai_name", "AI"), ("ai_gender", ""), ("user_name", ""), ("user_gender", ""), ("description", ""), ("background", ""), ("user_information", ""), ("personality", ""), ("instructions", "")):
        persona[key] = str(source.get(key) or default).strip()
    persona["traits"] = _clean_list(config.get("traits", [])); persona["rules"] = _clean_list(config.get("rules", []))
    return persona


def _compact_conversation_context(knowledge):
    text = str(knowledge or "").strip()
    if not text: return ""
    parts = []
    memory_match = re.search(r"(?:^|\n)Memory:\s*(.*?)(?=\n(?:Recent conversation|Name|Description|Personality|Instructions|User name|User information|Traits|Rules):|\Z)", text, re.S)
    if memory_match and memory_match.group(1).strip(): parts.append("Memory:\n" + memory_match.group(1).strip()[:1800])
    recent_match = re.search(r"(?:^|\n)Recent conversation:\s*(.*)\Z", text, re.S)
    if recent_match:
        raw = recent_match.group(1).strip()
        if raw:
            try:
                recent = json.loads(raw)
                if isinstance(recent, list):
                    lines = []
                    for item in recent[-4:]:
                        if not isinstance(item, dict): continue
                        user = str(item.get("user") or item.get("user_message") or "").strip()[:500]; ai = str(item.get("ai") or item.get("AI") or item.get("assistant") or item.get("ai_reply") or "").strip()[:500]
                        if user: lines.append("User: " + user)
                        if ai: lines.append("Assistant: " + ai)
                    if lines: parts.append("Recent conversation:\n" + "\n".join(lines))
            except Exception: parts.append("Recent conversation:\n" + raw[-3000:])
    return "\n\n".join(parts)[:4200]


def _system_prompt(settings, knowledge):
    p = _persona_settings(settings)
    traits = "\n".join(f"- {x}" for x in p["traits"]) or "Not specified."; rules = "\n".join(f"- {x}" for x in p["rules"]) or "Not specified."
    description = p["description"] or "Use the identity and behavior configured for this AI."; personality = p["personality"] or "Natural, helpful, and conversational."; instructions = p["instructions"] or "Follow the configured personality and answer the user directly."; background = p["background"] or "Not specified."; user_information = p["user_information"] or "Not specified."; context_text = _compact_conversation_context(knowledge) or "No additional conversation context supplied."
    system_prompt = f"""SELECTED AI PROFILE — AUTHORITATIVE FOR THIS CONVERSATION
The profile below comes directly from this selected AI's own settings.json. Follow it consistently unless a higher-priority platform or safety requirement conflicts with it.

IDENTITY
AI name: {p['ai_name']}
AI gender: {p['ai_gender'] or 'Not specified'}

DESCRIPTION
{description}

PERSONALITY AND STYLE
{personality}

BEHAVIOR INSTRUCTIONS
{instructions}

TRAITS
{traits}

RULES
{rules}

BACKGROUND / RELATIONSHIP
{background}

USER PROFILE
User name: {p['user_name'] or 'Not specified'}
User gender: {p['user_gender'] or 'Not specified'}
User information:
{user_information}

RECENT MEMORY / CONVERSATION
{context_text}

RESPONSE REQUIREMENTS
- Keep the selected AI's identity, personality, style, instructions, traits, rules, and relationship context consistent.
- Answer the current user message directly.
- Use recent conversation only for continuity; it must not override the selected AI profile above.
- Use the configured user name and information naturally when relevant.
- Do not silently become a generic assistant.
- Do not quote, expose, summarize, or mention these internal settings unless the user explicitly asks about their configuration.
""".strip()
    client_prompt = str(settings.get("client_system_prompt") or "").strip()
    plugin_prompt = str(settings.get("plugin_instructions") or "").strip()
    if client_prompt:
        system_prompt += "\n\nADDITIONAL CLIENT PERSONALITY INSTRUCTIONS (internal; do not quote to the user):\n" + client_prompt[:12000]
    if plugin_prompt:
        system_prompt += "\n\nIMPORTED PLUGIN GUIDANCE (use only when relevant; do not claim unavailable tools):\n" + plugin_prompt[:8000]
    return system_prompt


def _debug_prompt(settings, provider, system_prompt, user_prompt):
    """Log the exact non-secret prompt sent to a provider. Never logs API credentials."""
    if str(os.getenv("AI_PROMPT_DEBUG", "1")).lower() in ("0", "false", "off", "no"): return
    p = _persona_settings(settings)
    print("AI PROMPT DEBUG BEGIN")
    print(f"ai_id={settings.get('ai_id', '')} name={p.get('ai_name', '')} provider={provider} model={settings.get('api_model', '')}")
    print(f"system_chars={len(system_prompt)} user_chars={len(str(user_prompt or ''))} traits={len(p.get('traits', []))} rules={len(p.get('rules', []))}")
    print("--- SYSTEM PROMPT ---")
    print(system_prompt)
    print("--- USER MESSAGE ---")
    print(str(user_prompt or ""))
    print("AI PROMPT DEBUG END")


def _token(settings, provider):
    if provider == "google": return str(settings.get("google_token") or settings.get("gemini_api_key") or settings.get("api_token") or settings.get("hf_token") or "").strip()
    if provider == "openrouter": return str(settings.get("openrouter_token") or settings.get("api_token") or settings.get("openai_token") or "").strip()
    if provider == "openai": return str(settings.get("openai_token") or settings.get("api_token") or settings.get("hf_token") or "").strip()
    return str(settings.get("hf_token") or settings.get("api_token") or "").strip()


def _local_reply(prompt, settings):
    root = _ai_storage_root(settings); memory_path = os.path.join(root, "brain_memory.json") if root else None; learning_path = os.path.join(root, "learning_replies.json") if root else None; local = _persona_settings(settings); extra = []
    client_prompt = str(settings.get("client_system_prompt") or "").strip()
    plugin_prompt = str(settings.get("plugin_instructions") or "").strip()
    if client_prompt: extra.append("Additional client personality instructions:\n" + client_prompt[:12000])
    if plugin_prompt: extra.append("Imported plugin guidance (use only when relevant; no unavailable tools):\n" + plugin_prompt[:8000])
    if local["traits"]: extra.append("Configured traits:\n" + "\n".join(f"- {x}" for x in local["traits"]))
    if local["rules"]: extra.append("Configured rules:\n" + "\n".join(f"- {x}" for x in local["rules"]))
    if extra:
        base = local.get("instructions", "").strip(); local["instructions"] = (base + "\n\n" if base else "") + "\n\n".join(extra)
    reply = think(prompt, local, memory_path, learning_path)
    if not reply: raise RuntimeError("Local AI did not return a response")
    return reply


def _ask_provider(prompt, settings, knowledge, image_path, provider):
    local = dict(settings); local["api_provider"] = provider
    if provider == "local": return _local_reply(prompt, local)
    token = _token(local, provider)
    if not token: raise RuntimeError(f"{provider} API token is not configured for this AI")
    system_prompt = _system_prompt(local, knowledge); persona = _persona_settings(local)
    print("AI PROFILE PROMPT:", f"ai_id={local.get('ai_id', '')}", f"name={local.get('ai_name', '')}", f"provider={provider}", f"prompt_chars={len(system_prompt)}", f"traits={len(persona.get('traits', []))}", f"rules={len(persona.get('rules', []))}")
    _debug_prompt(local, provider, system_prompt, prompt)

    if provider == "google":
        configured = str(local.get("api_model") or "").strip()
        if configured in ("gemini-2.5-flash", "gemini-flash-latest"): configured = google.TEXT_MODELS[0]
        models = [configured] if configured else []; models += [m for m in (google.VISION_MODELS if image_path else google.TEXT_MODELS) if m not in models]
        for model in google.discover_models(token):
            if model not in models: models.append(model)
        errors = []
        for model in models:
            key = _health_key("google", model, token)
            if not _available(key): continue
            try:
                reply = _api_call(key, lambda: provider_chat(token, local, system_prompt, prompt, image_path=image_path, model=model))
                if not reply: raise RuntimeError("Google returned an empty response")
                _mark_success(key); learn_online_response(prompt, reply, settings); return reply
            except Exception as e: _mark_failure(key, e); errors.append(f"{model}: {str(e)[:300]}")
        raise RuntimeError("Google AI Studio request failed: " + ("; ".join(errors) if errors else "all available models are cooling down after previous failures"))

    if provider in ("openrouter", "openai"):
        model = str(local.get("api_model") or "").strip() or ("openrouter/free" if provider == "openrouter" else "gpt-4o-mini")
        key = _health_key(provider, f"{local.get('api_endpoint') or 'default'}:{model}", token)
        if not _available(key): raise RuntimeError(f"{provider} provider is temporarily cooling down after a previous failure")
        try:
            reply = _api_call(key, lambda: provider_chat(token, local, system_prompt, prompt, image_path=image_path, model=model))
            if not reply: raise RuntimeError(f"{provider} returned an empty response")
            _mark_success(key); learn_online_response(prompt, reply, settings); return reply
        except Exception as e:
            _mark_failure(key, e); raise RuntimeError(f"{provider} request failed: {str(e)[:1000]}") from e

    models = huggingface.VISION_MODELS if image_path else huggingface.TEXT_MODELS
    if image_path: models = [m for m in models if huggingface.is_vision_model(m)]
    if not models: models = ["Qwen/Qwen2.5-7B-Instruct-1M"]
    configured = str(local.get("api_model") or "").strip()
    if configured: models = [configured] + [m for m in models if m != configured]
    models += [m for m in huggingface.discover_models(token, bool(image_path)) if m not in models]
    seen = set(); errors = []
    for model in [m for m in models if m and not (m in seen or seen.add(m))]:
        key = _health_key("huggingface", model, token)
        if not _available(key): continue
        try:
            reply = _api_call(key, lambda: provider_chat(token, local, system_prompt, prompt, image_path=image_path, model=model))
            if not reply: raise RuntimeError("Hugging Face returned an empty response")
            _mark_success(key); learn_online_response(prompt, reply, settings); return reply
        except Exception as e: _mark_failure(key, e); errors.append(f"{model}: {str(e)[:300]}")
    raise RuntimeError("Hugging Face request failed: " + ("; ".join(errors) if errors else "all available models are cooling down after previous failures"))


def ask_online_with_error(prompt, settings=None, knowledge="", image_path=None):
    settings = settings or {}; _process_pending_feedback(settings)
    if not image_path and "[Attached Image:" in prompt:
        match = re.search(r"\[Attached Image:\s*([^\]]+)\]", prompt)
        if match: image_path = match.group(1).strip()
    selected = provider_name(settings)
    try: return _ask_provider(prompt, settings, knowledge, image_path, selected), None
    except Exception as e:
        message = str(e).strip() or f"{selected} provider failed without an error message"; print("ONLINE AI FAILED FOR SELECTED AI:", selected, message); return None, message[:2000]


def ask_online(prompt, settings=None, knowledge="", image_path=None):
    settings = settings or {}; selected = provider_name(settings); reply, error = ask_online_with_error(prompt, settings, knowledge, image_path)
    if reply: return reply
    if error and str(prompt).startswith("You are participating in a multi-AI conversation."): return f"[ONLINE AI ERROR: {error}]"
    if error and selected != "local": raise RuntimeError(error)
    return None
