"""OpenAI-совместимый клиент: цепочка фолбэка провайдеров + ротация API-ключей + цикл вызова инструментов.

На aiohttp — его и так тянет aiogram, второй http-клиент в проект не заводим.
Поддерживает:
- Пул и ротацию API-ключей для каждого провайдера (через GOOGLE_API_KEYS, GOOGLE_API_KEY_1..N,
  comma-separated значения в .env или динамический список).
- Round-robin распределение нагрузки между активными ключами.
- Автоматический кулдаун на 429 (Resource Exhausted / Rate Limit) с мгновенным переключением
  на следующий доступный ключ.
- Фолбэк на следующую модель/провайдера, если исчерпаны все ключи текущей.
- Стриминга нет: телеграм всё равно отдаёт сообщение целиком.
"""
import asyncio
import contextvars
import inspect
import json
import logging
import os
import re
import time
from typing import Any, Awaitable, Callable, TypedDict

import aiohttp

from bot.history import clean_message
from health_core.config import local_now

log = logging.getLogger(__name__)

_COOLDOWN_NOT_FOUND_S = 86400   # 24 ч — модель не найдена / удалена
_COOLDOWN_RATE_LIMIT_S = 3600   # 1 ч — rate limit
_COOLDOWN_DEFAULT_S = 300       # 5 мин — прочие ошибки

class Provider(TypedDict, total=False):
    base_url: str
    api_key_env: str
    model: str
    api_keys: list[str]


class KeyState:
    def __init__(self) -> None:
        self.cooldown_until: float = 0.0
        self.failure_count: int = 0
        self.last_status: int | None = None
        self.last_error: str | None = None


# Состояние ключей: key_hash/key -> KeyState
_KEY_STATES: dict[str, KeyState] = {}
# Индекс round-robin ротации для каждого env_var
_ROTATION_INDEX: dict[str, int] = {}


def _mask_key(key: str) -> str:
    """Маскирует ключ для безопасного вывода в лог (только последние 4 символа)."""
    if not key:
        return "none"
    if len(key) <= 6:
        return "***"
    return f"...{key[-4:]}"


def get_provider_keys(provider: Provider) -> list[str]:
    """Извлекает все доступные API-ключи для провайдера из прямого списка или переменных окружения.
    
    Поддерживает:
    1. Прямой список provider['api_keys']
    2. Имя переменной provider['api_key_env'] (например, GOOGLE_API_KEY)
    3. Множественные переменные (GOOGLE_API_KEYS, GOOGLE_API_KEY_LIST)
    4. Нумерованные переменные (GOOGLE_API_KEY_1, GOOGLE_API_KEY_2, ...)
    5. Разделители: запятая, точка с запятой, перенос строки.
    """
    if provider.get("api_keys"):
        return [k.strip() for k in provider["api_keys"] if k and k.strip()]

    env_var = provider.get("api_key_env", "").strip()
    if not env_var:
        return []

    candidates = [env_var]
    if not env_var.endswith("S"):
        candidates.append(env_var + "S")
        candidates.append(env_var + "_LIST")

    for i in range(1, 20):
        candidates.append(f"{env_var}_{i}")

    keys: list[str] = []
    for var_name in candidates:
        val = os.environ.get(var_name, "")
        if val:
            for part in re.split(r"[\n,;]+", val):
                k = part.strip()
                # Игнорируем комментарии #...
                if k and not k.startswith("#") and k not in keys:
                    keys.append(k)

    key_idx = provider.get("key_index")
    if isinstance(key_idx, int) and not isinstance(key_idx, bool) and 0 <= key_idx < len(keys):
        return [keys[key_idx]]

    return keys


def _key_id(key: str, model: str = "") -> str:
    return f"{model}:{key}" if model else key


def _get_key_state(key: str, model: str = "") -> KeyState:
    k = _key_id(key, model)
    state = _KEY_STATES.get(k)
    if state is None:
        state = _KEY_STATES[k] = KeyState()
    return state


def _ordered_keys(env_name: str, keys: list[str], model: str = "") -> list[str]:
    """Сортирует ключи для запроса: сначала здоровые (не на кулдауне) с round-robin сдвигом,
    затем те, у кого кулдаун истекает раньше."""
    if not keys:
        return []
    now = time.time()

    idx = _ROTATION_INDEX.get(env_name, 0) % len(keys)
    _ROTATION_INDEX[env_name] = (idx + 1) % len(keys)
    rotated = keys[idx:] + keys[:idx]

    healthy = [k for k in rotated if _get_key_state(k, model).cooldown_until <= now]
    cooling = [k for k in rotated if _get_key_state(k, model).cooldown_until > now]
    cooling.sort(key=lambda k: _get_key_state(k, model).cooldown_until)

    return healthy + cooling


DEFAULT_TIMEOUT_S = 25.0  # чат: 25с хватает с запасом. Не меняется, если вызывающий
# не передал timeout_s — так поведение обычного чата не трогается.


async def _post(session: aiohttp.ClientSession, url: str, headers: dict, payload: dict,
                 timeout_s: float = DEFAULT_TIMEOUT_S) -> tuple[int, dict]:
    # Вынесено отдельной функцией специально ради самотеста: подменяем её,
    # чтобы проверить фолбэк и цикл инструментов без похода в сеть.
    # timeout_s параметром: обычный чат передаёт 25с (или bot.request_timeout_s
    # из config.yaml), консилиум (bot/council.py) — свои council.timeout_s
    # (минуты): Kimi с глубоким рассуждением часто не укладывается в 25с.
    # sock_connect=5 всегда короткий — быстро отсекает мёртвый маршрут.
    timeout = aiohttp.ClientTimeout(total=timeout_s, sock_connect=5)
    async with session.post(url, headers=headers, json=payload, timeout=timeout) as resp:
        try:
            body = await resp.json(content_type=None)
        except (aiohttp.ContentTypeError, json.JSONDecodeError, ValueError):
            body = {"raw": await resp.text()}
        if isinstance(body, dict):
            body["_headers"] = dict(resp.headers)
        return resp.status, body


def _parse_retry_delay(body: Any, default: float = 60.0) -> float:
    """Пытается извлечь время ожидания из ответа об ошибке 429."""
    if isinstance(body, dict):
        headers = body.get("_headers", {})
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if retry_after:
            try:
                return max(5.0, float(retry_after))
            except ValueError:
                pass
        
        # 1. Google Gemini error structure: details -> retryDelay
        error_info = body.get("error", {})
        if isinstance(error_info, dict):
            details = error_info.get("details", [])
            if isinstance(details, list):
                for item in details:
                    if isinstance(item, dict) and "retryDelay" in item:
                        raw = str(item["retryDelay"]).rstrip("s")
                        try:
                            return max(5.0, float(raw))
                        except ValueError:
                            pass
            msg = str(error_info.get("message", ""))
            m = re.search(r"retry in ([\d\.]+)s", msg)
            if m:
                try:
                    return max(5.0, float(m.group(1)))
                except ValueError:
                    pass
    return default


def _has_thought_signature(m: dict) -> bool:
    """Проверяет наличие thought_signature (Gemini 3.x) в сообщении или вызовах инструментов."""
    if m.get("thought_signature") or m.get("extra_content"):
        return True
    tool_calls = m.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict):
                if tc.get("thought_signature") or tc.get("extra_content"):
                    return True
                fn = tc.get("function")
                if isinstance(fn, dict) and (fn.get("thought_signature") or fn.get("extra_content")):
                    return True
    return False


def _convert_tool_calls_to_text(messages: list[dict], force_all: bool = False) -> list[dict]:
    """Конвертирует tool_calls и tool-ответы в обычные текстовые сообщения для Google Gemini,
    если они чужие (без thought_signature) или принудительно (force_all)."""
    foreign_tc_ids: set[str] = set()
    tool_id_to_name: dict[str, str] = {}
    for m in messages:
        if m.get("role") == "assistant":
            is_foreign = force_all or (bool(m.get("tool_calls")) and not _has_thought_signature(m))
            for tc in m.get("tool_calls") or []:
                if isinstance(tc, dict):
                    call_id = tc.get("id")
                    fn = tc.get("function")
                    name = fn.get("name") if isinstance(fn, dict) else None
                    if call_id and name:
                        tool_id_to_name[call_id] = name
                    if is_foreign and call_id:
                        foreign_tc_ids.add(call_id)

    has_foreign_assistant = force_all or any(
        m.get("role") == "assistant" and m.get("tool_calls") and not _has_thought_signature(m)
        for m in messages
    )
    if not has_foreign_assistant and not foreign_tc_ids:
        return messages

    converted: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls") and (force_all or not _has_thought_signature(m)):
            call_lines = []
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                name = fn.get("name", "tool")
                args = fn.get("arguments", "")
                call_lines.append(f"Вызов функции {name}({args})")
            calls_desc = "\n".join(call_lines)

            parts = []
            if m.get("content"):
                parts.append(str(m["content"]))
            if calls_desc:
                parts.append(calls_desc)

            c = dict(m)
            c.pop("tool_calls", None)
            c["content"] = "\n".join(parts) if parts else ""
            converted.append(c)
        elif role == "tool" and (force_all or m.get("tool_call_id") in foreign_tc_ids or not foreign_tc_ids):
            call_id = m.get("tool_call_id", "")
            fn_name = tool_id_to_name.get(call_id, "")
            res_content = m.get("content", "")
            if fn_name:
                text = f"Результат вызова {fn_name}: {res_content}"
            else:
                text = f"Результат вызова: {res_content}"
            converted.append({
                "role": "user",
                "content": text,
            })
        else:
            converted.append(m)

    return converted


def _build_clean_messages(messages: list[dict], is_google: bool = False, force_text_tools: bool = False) -> list[dict]:
    """Формирует очищенные сообщения для API. Сохраняет ВСЕ поля assistant-сообщения
    (включая thought_signature/extra_content). Для Google Gemini конвертирует чужие
    tool_calls (без thought_signature) в текстовый формат."""
    source = _convert_tool_calls_to_text(messages, force_all=force_text_tools) if (is_google or force_text_tools) else messages
    clean = []
    for m in source:
        if m.get("role") == "assistant":
            c = clean_message(m)
            if m.get("content") is not None:
                c["content"] = m["content"]
            elif not m.get("tool_calls"):
                c["content"] = ""
            else:
                c["content"] = None
            if not c.get("tool_calls"):
                c.pop("tool_calls", None)
            clean.append(c)
        else:
            clean.append(m)
    return clean


def _record_usage(model: str, body: dict) -> None:
    """Одна строка llm_calls на каждый успешный ответ провайдера. Живёт в chat(), а не в
    run_loop: через chat идут и цикл агента, и консилиум (bot/council.py), и сжатие
    истории — так считаются все вызовы, и ровно по разу (фолбэк на другого провайдера
    не успевает записать: запись только после 200 с валидным message).
    Синхронная, вызывается через to_thread: тот копирует ContextVar, а из него берём
    звонящего и пояс (local_now). Никогда не бросает: учёт не должен ломать ход."""
    try:
        from health_core.db import connect
        from plugin import tools as _tools

        usage = body.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        caller = _tools._CALLER_FALLBACK.get()
        conn = connect()
        try:
            conn.execute("PRAGMA busy_timeout=500")  # не держим ход из-за занятой БД
            user_id = None
            if caller:
                row = conn.execute("SELECT id FROM users WHERE telegram_user_id=?", (caller,)).fetchone()
                user_id = row["id"] if row else None
            conn.execute(
                "INSERT INTO llm_calls(user_id, created_at, model, tokens_in, tokens_out) VALUES (?, ?, ?, ?, ?)",
                (user_id, local_now().strftime("%Y-%m-%d %H:%M:%S"), model,
                 usage.get("prompt_tokens"), usage.get("completion_tokens")),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        log.warning("не удалось записать llm_calls", exc_info=True)


# --- Anthropic Messages API (provider.api == "anthropic") -------------------------
# Остальная часть бота говорит на формате OpenAI chat/completions: переводим туда-обратно
# на границе chat(), чтобы run_loop, история и тулы ничего не знали о втором формате.
_ANTHROPIC_VERSION = "2023-06-01"


def _anthropic_blocks(content: Any) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text"):
            blocks.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            head, _, data = url.partition(",")
            if head.startswith("data:") and ";base64" in head:
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": head[5:].split(";")[0], "data": data}})
    return blocks


def _to_anthropic(provider: dict, messages: list[dict], tools: list[dict] | None) -> tuple[str, dict]:
    """(url, payload) запроса к Messages API из сообщений/тулов в формате OpenAI."""
    system, out = [], []

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:   # tool_result-ы одного хода и соседние реплики — одним сообщением
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role = m.get("role")
        if role == "system":
            system.append(m.get("content") or "")
        elif role == "user":
            push("user", _anthropic_blocks(m.get("content")))
        elif role == "assistant":
            blocks = _anthropic_blocks(m.get("content"))
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                try:
                    args = _tool_arguments(tc)
                except ValueError:
                    args = {}
                blocks.append({"type": "tool_use", "id": tc.get("id"), "name": fn.get("name"),
                               "input": args if isinstance(args, dict) else {}})
            push("assistant", blocks)
        elif role == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id"),
                           "content": str(m.get("content") or "")}])

    payload: dict[str, Any] = {"model": provider["model"], "messages": out,
                               "max_tokens": provider.get("max_tokens", 4096)}
    if system:
        payload["system"] = "\n\n".join(system)
    for k in ("temperature", "top_p"):
        if k in provider:
            payload[k] = provider[k]
    if tools and not provider.get("disable_tools"):
        payload["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                             "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
                            for t in tools]
        payload["tool_choice"] = {"type": "auto"}
    return f"{provider['base_url'].rstrip('/')}/v1/messages", payload


def _from_anthropic(body: dict) -> dict:
    """Ответ Messages API -> тело в формате OpenAI chat/completions."""
    text, calls = [], []
    for b in body["content"]:
        if b.get("type") == "text":
            text.append(b.get("text", ""))
        elif b.get("type") == "tool_use":
            calls.append({"id": b["id"], "type": "function", "function": {
                "name": b["name"], "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}})
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = calls
    u = body.get("usage") or {}
    return {"choices": [{"message": message}],
            "usage": {"prompt_tokens": u.get("input_tokens"), "completion_tokens": u.get("output_tokens")}}


# Модели, реально ответившие в текущем ходе (бот кладёт сюда список перед run_loop):
# по нему человеку сообщают, что основная модель не отвечала и ход вела запасная.
USED_MODELS: contextvars.ContextVar[list | None] = contextvars.ContextVar("used_models", default=None)


def _note_used(model: str) -> None:
    used = USED_MODELS.get()
    if used is not None and model not in used:
        used.append(model)


async def chat(session: aiohttp.ClientSession, messages: list[dict], tools: list[dict],
                providers: list[Provider], timeout_s: float = DEFAULT_TIMEOUT_S,
                force_tool: str | None = None) -> dict:
    """Идёт по providers по порядку, ротирует API-ключи для каждого провайдера,
    возвращает choices[0].message первого, кто ответил 200.

    Фолбэк на следующий ключ: 429 (Resource Exhausted / Rate Limit), 401/403 (Invalid Key).
    Фолбэк на следующего провайдера: когда все ключи текущего провайдера исчерпаны,
    сетевая ошибка/таймаут, 5xx или битый ответ.

    timeout_s — таймаут одного HTTP-запроса (см. _post); по умолчанию как в
    обычном чате, консилиум (bot/council.py) передаёт свой для медленных моделей анализа.
    """
    failures: list[str] = []

    sizes = {"system": 0, "history": 0, "tool_results": 0}
    for m in messages:
        role = m.get("role")
        key = "system" if role == "system" else "tool_results" if role == "tool" else "history"
        sizes[key] += len(str(m.get("content") or ""))
        if key == "history":
            sizes[key] += len(json.dumps(m.get("tool_calls") or [], ensure_ascii=False))
    log.info("размер запроса: system=%d history=%d tool_results=%d tools=%d симв",
             sizes["system"], sizes["history"], sizes["tool_results"],
             len(json.dumps(tools, ensure_ascii=False)))

    def _cooling(p: dict) -> bool:
        keys = get_provider_keys(p)
        return bool(keys) and all(_get_key_state(k, model=p.get("model", "")).cooldown_until > time.time()
                                  for k in keys)

    for provider in providers:
        env_name = provider.get("api_key_env", "DEFAULT_KEY")
        all_keys = get_provider_keys(provider)

        if not all_keys:
            msg = f"{provider.get('model')}: нет ключей в переменной {env_name}"
            log.warning(msg)
            failures.append(msg)
            continue
        # Все ключи на кулдауне (таймаут, квота): без этого провайдер с одним ключом
        # брался на каждом ходе и съедал 25 с таймаута. Пробуем его, только если живых нет.
        if _cooling(provider) and any(get_provider_keys(p) and not _cooling(p) for p in providers):
            failures.append(f"{provider.get('model')}: все ключи на кулдауне, пропущен")
            continue

        # Кулдаун ключа привязан к модели: у каждой модели своя квота.
        scope = provider.get("model", "")
        ordered_keys = _ordered_keys(env_name, all_keys, model=scope)
        prov_timeout = float(provider.get("timeout_s", timeout_s))

        url = f"{provider['base_url'].rstrip('/')}/chat/completions"
        is_google = "googleapis.com" in provider.get("base_url", "")
        clean_messages = _build_clean_messages(messages, is_google=is_google)

        payload: dict[str, Any] = {
            "model": provider["model"],
            "messages": clean_messages,
            "tool_choice": "auto",
        }
        if "max_tokens" in provider:
            payload["max_tokens"] = provider["max_tokens"]
        if "temperature" in provider:
            payload["temperature"] = provider["temperature"]
        if "top_p" in provider:
            payload["top_p"] = provider["top_p"]
        if "reasoning_effort" in provider:
            payload["reasoning_effort"] = provider["reasoning_effort"]
        if "seed" in provider:
            payload["seed"] = provider["seed"]
        if "chat_template_kwargs" in provider and isinstance(provider["chat_template_kwargs"], dict):
            payload["chat_template_kwargs"] = provider["chat_template_kwargs"]
        if "extra_body" in provider and isinstance(provider["extra_body"], dict):
            payload.update(provider["extra_body"])
        if "extra_payload" in provider and isinstance(provider["extra_payload"], dict):
            payload.update(provider["extra_payload"])

        disable_tools = provider.get("disable_tools", False) or provider["model"].lower().startswith("gemma")
        if tools and not disable_tools:
            payload["tools"] = tools
        elif not tools or disable_tools:
            payload.pop("tool_choice", None)

        anthropic = provider.get("api") == "anthropic"
        if anthropic:
            url, payload = _to_anthropic(provider, clean_messages, tools)
        if force_tool and "tools" in payload:
            payload["tool_choice"] = ({"type": "tool", "name": force_tool} if anthropic else
                                      {"type": "function", "function": {"name": force_tool}})

        for key in ordered_keys:
            state = _get_key_state(key, model=scope)
            now = time.time()
            if state.cooldown_until > now and any(
                _get_key_state(k, model=scope).cooldown_until <= now for k in ordered_keys
            ):
                # Пропускаем ключ на кулдауне, только если СЕЙЧАС есть другой
                # реально здоровый — статичный снимок healthy_keys до цикла не
                # видел, что здоровые ключи сами ушли в кулдаун по ходу перебора.
                continue

            headers = {
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
            }
            if anthropic:
                headers["anthropic-version"] = _ANTHROPIC_VERSION

            try:
                status, body = await _post(session, url, headers, payload, timeout_s=prov_timeout)
                if anthropic and status == 200:
                    try:
                        body = _from_anthropic(body)
                    except (KeyError, TypeError):
                        pass  # битый ответ: ниже сработает штатная ветка «200, но битый ответ»
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                msg = f"{provider['model']} (key {_mask_key(key)}): сетевая ошибка/таймаут — {exc!r}"
                log.warning(msg)
                failures.append(msg)
                state.cooldown_until = time.time() + _COOLDOWN_DEFAULT_S
                state.failure_count += 1
                # Сетевая ошибка часто на уровне хоста/провайдера — пробуем следующий ключ или провайдера
                continue

            if status == 200:
                # Успешный ответ: сбрасываем кулдаун ключа
                state.cooldown_until = 0.0
                state.failure_count = 0
                state.last_status = 200
                try:
                    message = dict(body["choices"][0]["message"])
                except (KeyError, IndexError, TypeError) as exc:
                    msg = f"{provider['model']} (key {_mask_key(key)}): 200, но битый ответ — {exc!r}, тело={body!r}"
                    log.warning(msg)
                    failures.append(msg)
                    continue
                await asyncio.to_thread(_record_usage, provider["model"], body)
                _note_used(provider["model"])
                return message

            # Обработка ошибок по ключу
            state.last_status = status
            state.failure_count += 1

            if status == 404:
                # Модель не найдена / закрыта — кулдаун на 24 часа и сразу переход к следующему провайдеру
                state.cooldown_until = time.time() + _COOLDOWN_NOT_FOUND_S
                log.warning("%s (key %s): HTTP 404 модель не найдена, переход к следующему провайдеру — %s",
                            provider["model"], _mask_key(key), _short(body, 180))
                failures.append(f"{provider['model']}[{_mask_key(key)}]: HTTP 404 NotFound")
                break

            if status == 413:
                # Превышен лимит размера запроса/токенов провайдера (например, Groq TPM/ITPM)
                log.warning("%s (key %s): HTTP 413 превышен лимит размера/токенов, переход к следующему провайдеру — %s",
                            provider["model"], _mask_key(key), _short(body, 180))
                failures.append(f"{provider['model']}[{_mask_key(key)}]: HTTP 413 PayloadTooLarge")
                break

            if status == 429:
                delay = _parse_retry_delay(body, default=60.0)
                state.cooldown_until = time.time() + delay
                log.warning("%s (key %s): HTTP 429 лимит/квота (кулдаун %.0fс), ротация на следующий ключ — %s",
                            provider["model"], _mask_key(key), delay, _short(body, 180))
                failures.append(f"{provider['model']}[{_mask_key(key)}]: 429 RateLimit/Quota — {_short(body, 120)}")
                # Мгновенно пробуем следующий ключ для этой же модели!
                continue

            if status in (401, 402, 403):
                # Неверный ключ, баланс или запрет доступа: ставим кулдаун на 1 час
                state.cooldown_until = time.time() + _COOLDOWN_RATE_LIMIT_S
                log.warning("%s (key %s): HTTP %s ошибка авторизации/баланса, ротация на следующий ключ",
                            provider["model"], _mask_key(key), status)
                failures.append(f"{provider['model']}[{_mask_key(key)}]: HTTP {status} Auth/BalanceError")
                continue

            if "not available for this key" in str(body).lower():
                # Ключ не подходит к модели: повтор через 5 минут бесполезен, как и при ошибке авторизации
                state.cooldown_until = time.time() + _COOLDOWN_RATE_LIMIT_S
                log.warning("%s (key %s): HTTP %s модель недоступна для этого ключа, ротация на следующий ключ",
                            provider["model"], _mask_key(key), status)
                failures.append(f"{provider['model']}[{_mask_key(key)}]: HTTP {status} ModelNotAvailableForKey")
                continue

            if status in (400, 422):
                if status == 400 and is_google and "thought_signature" in str(body).lower():
                    # Google отклонил запрос из-за thought_signature:
                    # повторяем запрос к этому же провайдеру со всеми tool_calls, переведёнными в текст
                    log.warning("%s (key %s): HTTP 400 thought_signature, повтор с принудительной конвертацией tool_calls в текст",
                                provider["model"], _mask_key(key))
                    retry_payload = dict(payload)
                    retry_payload["messages"] = _build_clean_messages(messages, is_google=True, force_text_tools=True)
                    try:
                        retry_status, retry_body = await _post(session, url, headers, retry_payload, timeout_s=prov_timeout)
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        log.warning("%s (key %s): сетевая ошибка при повторе 400 — %r", provider["model"], _mask_key(key), exc)
                    else:
                        if retry_status == 200:
                            state.cooldown_until = 0.0
                            state.failure_count = 0
                            state.last_status = 200
                            try:
                                message = dict(retry_body["choices"][0]["message"])
                            except (KeyError, IndexError, TypeError) as exc:
                                log.warning("%s (key %s): 200 на повторе, но битый ответ — %r", provider["model"], _mask_key(key), exc)
                            else:
                                await asyncio.to_thread(_record_usage, provider["model"], retry_body)
                                _note_used(provider["model"])
                                return message

                # Ошибка схемы/параметров (не поддерживаются tools или thinking) — переход к след. провайдеру
                log.warning("%s (key %s): HTTP %s ошибка запроса, переход к следующему провайдеру — %s",
                            provider["model"], _mask_key(key), status, _short(body, 200))
                failures.append(f"{provider['model']}[{_mask_key(key)}]: HTTP {status} — {_short(body, 150)}")
                break

            # Прочие 4xx / 5xx
            state.cooldown_until = time.time() + _COOLDOWN_DEFAULT_S
            log.warning("%s (key %s): HTTP %s — %s", provider["model"], _mask_key(key), status, _short(body, 200))
            failures.append(f"{provider['model']}[{_mask_key(key)}]: HTTP {status} — {_short(body, 150)}")

    raise RuntimeError("Все провайдеры упали: " + "; ".join(failures))


def _short(value: Any, limit: int = 300) -> str:
    """Обрезка для лога: аргументы и результаты бывают на килобайты, а лог
    должен оставаться читаемым."""
    value_str = " ".join(str(value).split())
    return value_str if len(value_str) <= limit else value_str[:limit] + f"…(+{len(value_str) - limit})"


def _tool_arguments(call: dict) -> dict:
    """Один контракт аргументов для исполнения и ключа повторного вызова."""
    raw_args = call["function"].get("arguments")
    if raw_args is None or raw_args == "":
        raw_args = "{}"
    try:
        args = json.loads(raw_args)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"не удалось разобрать arguments: {exc}") from exc
    if not isinstance(args, dict):
        raise ValueError("arguments должны быть JSON-объектом")
    # Модель (GPT) заполняет необязательные id нулями (water_id=0, user_id=0). Id в SQLite с 1,
    # а 0 хендлеры читают как «id указан» и ищут запись #0 вместо «последней».
    return {k: v for k, v in args.items()
            if not (k.endswith("_id") and v == 0 and not isinstance(v, bool))}


async def _run_one(call: dict, dispatch: Callable[[str, dict], str | Awaitable[str]]) -> str:
    """Один вызов инструмента: разбор аргументов + исполнение в потоке."""
    name = call["function"]["name"]
    raw_args = call["function"].get("arguments")
    try:
        args = _tool_arguments(call)
    except ValueError as exc:
        log.warning("битые arguments у tool_call %s: %s", name, exc)
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    try:
        if inspect.iscoroutinefunction(dispatch):
            result = await dispatch(name, args)
        else:
            result = await asyncio.to_thread(dispatch, name, args)
    except Exception as e:
        # Ранние инструменты хода уже закоммитили в БД: не роняем ход, иначе история
        # теряет их tool_calls и повтор пользователя дублирует запись.
        log.exception("tool %s упал", name)
        return json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
    log.info("tool %s(%s) -> %s", name, _short(raw_args), _short(result))
    return result


def _call_key(call: dict) -> tuple[str, str] | None:
    """(имя, канонические аргументы) — порядок ключей модель между повторами меняет.
    Невалидные аргументы -> None: такой вызов handler не запускает."""
    try:
        args = _tool_arguments(call)
    except ValueError:
        return None
    return call["function"]["name"], json.dumps(args, sort_keys=True, ensure_ascii=False)


# Приклеивается bot.main.with_tool_rules к результату инструмента; JSON-часть - всё до метки.
TOOL_RULES_MARK = "\n\n[ПРАВИЛА "


def _json_part(result: str) -> str:
    return result.split(TOOL_RULES_MARK, 1)[0]


def _error_text(result: str) -> str | None:
    """Текст ошибки, если результат инструмента - JSON-объект с ключом "error".
    {"saved": true, "warning": ...} ошибкой не считается."""
    try:
        data = json.loads(_json_part(result))
    except (ValueError, TypeError):
        return None
    return str(data["error"]) if isinstance(data, dict) and "error" in data else None


# Только утверждение о сделанном: «внести/внесу/записать» - предложение, «записанное питание»
# и «Записано воды» из статус-бара - не заявка на запись, «ты записал» - про человека.
_CLAIMS_WRITE = re.compile(
    r"(?<!ты )(?<!не )\b(?:записал[аи]?|внёс|внесл[аи]|добавил[аи]?|сохранил[аи]?|зафиксировал[аи]?)\b"
    r"|^[\W_]*записан[оаы]?[.!:]"
    r"|(?<!не )\bзаписано\b(?!\s+воды)",  # «... 650 мл воды — записано.» посреди строки
    re.IGNORECASE | re.MULTILINE)
# Пишут не только log_*: покупка в pharma, карточка продукта, запасы, планы. Не считать их
# записью = поправка «вызови запись» провоцирует повтор уже сделанного (дубль покупки).
_WRITE_TOOLS = frozenset({"pharma", "pantry", "food_lookup", "plan_day", "plans", "register_user",
                          "set_milestone", "equipment", "refeed", "sick", "style",
                          "import_scale_export", "drug_card_draft"})
# Человек сообщил о съеденном, а модель ответила без записи и без вопроса «записать?» / без
# честного «не записал»: формулировку «записала/готово/добавлено» не угадать, ловим по состоянию хода.
_DENIES_WRITE = re.compile(r"\bне\s+(?:записа|записы|внес|внёс|добав|сохран)|ничего не|не удалось|ошибк", re.IGNORECASE)
_FOOD_NOT_LOGGED = "В базу не записано: приём пищи не сохранён. Повтори сообщение - запишу заново."
_READ_ACTIONS = frozenset({"list", "get", "status", "show", "match", "search", "derived", "vs_actual", "fetch"})
_NOT_WRITTEN = ("Ничего не записал в базу: ответ утверждал запись, но ни одна запись не выполнилась. "
                "Повтори сообщение - запишу заново.")


def _is_write(name: str, args: dict | None) -> bool:
    return (name.startswith("log_") or name in _WRITE_TOOLS) and (args or {}).get("action") not in _READ_ACTIONS


def _receipt(name: str, args: dict | None, result: str) -> tuple[str | None, str | None]:
    """(строка о записи, строка итога дня) из результата инструмента - числа из базы,
    а не пересказ модели (она путала итоги и выдавала невыполненные записи)."""
    try:
        data = json.loads(_json_part(result))
    except (ValueError, TypeError):
        return None, None
    if not isinstance(data, dict) or "error" in data:
        return None, None
    if name == "log_food" and "deleted" in data:
        gone = ", ".join(f"{i.get('name')} {i['grams']:g} г" if i.get("grams") else str(i.get("name"))
                         for i in data["deleted"])
        return f"Удалено из #{data.get('food_log_id')}: {gone}.", None
    if name == "log_food" and "food_log_id" in data:
        items = ", ".join(f"{i.get('name')} {round(float(i['kcal']))} ккал" if i.get("kcal") is not None
                          else str(i.get("name")) for i in data.get("items") or [])
        day = re.search(r"По записям:[^\n]*", data.get("status_bar") or "")
        return f"Запись в журнале #{data['food_log_id']}: {items}.", day[0] if day else None
    if name == "log_water" and "water_id" in data and (args or {}).get("ml") is not None:
        line = f"Вода #{data['water_id']}: +{float(args['ml']):g} мл"
        if data.get("water_ml") is not None and data.get("water_target_ml"):
            line += f", за день {data['water_ml'] / 1000:.1f} / {data['water_target_ml'] / 1000:.1f} л"
        return line + ".", None
    return None, None


async def run_loop(session: aiohttp.ClientSession, messages: list[dict], tools: list[dict],
                    providers: list[Provider], dispatch: Callable[[str, dict], str | Awaitable[str]],
                    max_iters: int = 6, timeout_s: float = DEFAULT_TIMEOUT_S,
                    deadline_s: float | None = None, expect_food_write: bool = False) -> tuple[str, list[dict]]:
    """Цикл: chat → если есть tool_calls, исполнить все и повторить, иначе вернуть текст.

    Синхронный dispatch вызывается через asyncio.to_thread с переносом ContextVar
    личности звонящего. Асинхронный dispatch ожидается в текущем event loop,
    чтобы транспорт мог подтвердить доставку файла до ответа модели.
    """
    messages = list(messages)
    failed: dict[tuple[str, str], str] = {}  # вызовы с ошибкой в ЭТОМ ходе -> текст ошибки
    wrote = False  # была ли в этом ходе успешная запись (см. _is_write)
    food_wrote = False  # успешный log_food(add): вода или аптека приём пищи не заменяют
    logged_food: dict[tuple[str, str], str] = {}  # log_food(add), уже исполненный в ЭТОМ ходе -> результат
    force = None   # имя инструмента, вызов которого требуем на ближайшей итерации
    nudge = None   # служебная реплика-поправка, в историю не попадает
    empty_retried = False  # один повтор пустого ответа, отдельно от nudge
    receipts: list[str] = []
    day_line = None
    water_day = None
    started = time.monotonic()

    for i in range(max_iters):
        if i and deadline_s is not None and time.monotonic() - started > deadline_s:
            log.warning("ход превысил дедлайн %s с", deadline_s)
            break
        if force and not any((t.get("function") or {}).get("name") == force for t in tools):
            force = None
        try:
            try:
                message = await chat(session, messages, tools, providers, timeout_s=timeout_s, force_tool=force)
            except RuntimeError:
                if not force:
                    raise
                # провайдер отверг принудительный tool_choice: лучше обычный запрос, чем сорванный ход
                log.warning("принудительный вызов %s отвергнут, повтор без принуждения", force)
                message = await chat(session, messages, tools, providers, timeout_s=timeout_s)
        except RuntimeError as e:
            if not wrote:
                raise
            # Записи хода уже в базе. Без них в истории человек повторяет сообщение, и всё
            # пишется второй раз: ход сохраняем с результатами инструментов и честным итогом.
            log.error("модель недоступна после записи в этом ходе: %s", e)
            answer = "\n".join(["Модель сейчас недоступна, но записи этого сообщения уже в базе - повторять его не нужно."]
                               + receipts + ([day_line] if day_line else []))
            if nudge is not None:
                messages = [m for m in messages if m is not nudge]
            messages.append({"role": "assistant", "content": answer})
            return answer, messages
        force = None
        messages.append(clean_message(message))  # reasoning и пр. в историю не тащим

        tool_calls = message.get("tool_calls") or []
        if message.get("reasoning_content") or message.get("reasoning"):
            r = message.get("reasoning_content") or message.get("reasoning")
            log.info("модель вернула reasoning (%d симв)", len(r))

        if not tool_calls:
            # reasoning — внутреннее поле провайдера, а не ответ человеку.
            # Пустой content остаётся пустым даже при наличии reasoning.
            answer = message.get("content") or ""
            if not answer.strip() and not empty_retried:
                # Пустой ответ - сбой провайдера: один тихий повтор, прежде чем беспокоить человека
                log.warning("модель вернула пустой ответ, повтор")
                empty_retried = True
                messages.pop()
                continue
            if not answer.strip():
                answer = ("Модель не подготовила ответ. Перед повтором записи проверьте журнал: "
                          "часть действий могла выполниться.")
                messages[-1]["content"] = answer
            # Ответ «записал» без единого успешного log_* в этом ходе - выдумка (слабая
            # модель берёт цифры из вчерашней истории). Один раз просим сделать запись.
            claimed = not wrote and _CLAIMS_WRITE.search(answer)
            unlogged = (expect_food_write and not food_wrote and "?" not in answer
                        and not _DENIES_WRITE.search(answer))
            if claimed or unlogged:
                if nudge is None:
                    log.warning("ответ утверждает запись без записи, повтор: %s", _short(answer))
                    messages.pop()
                    nudge = {"role": "user", "content": (
                        "[Система] В этом ходе не было ни одной успешной записи приёма пищи в базу, а человек сообщил "
                        "о съеденном или ты написал, что запись сделана. Если человек просил записать - вызови нужный инструмент с данными "
                        "из его последних сообщений. Иначе честно скажи, что ничего не записано. Числа дня "
                        "бери только из результатов инструментов этого хода, не из прошлых сообщений.")}
                    messages.append(nudge)
                    force = "log_food" if unlogged else None
                    continue
                # Повтор с поправкой снова соврал - человеку уходит текст кода, не выдумка модели
                log.warning("ответ после поправки снова утверждает запись без записи: %s", _short(answer))
                answer = _NOT_WRITTEN if claimed else answer.rstrip() + "\n\n" + _FOOD_NOT_LOGGED
                messages[-1]["content"] = answer
            if receipts:
                # Модель копирует квитанции из прошлых ответов с выдуманными числами: свои строки-квитанции убираем.
                # В историю уходит ответ модели без квитанций, иначе она их имитирует снова.
                messages[-1]["content"] = answer
                body = re.sub(r"(?m)^\s*(?:Запись в журнале #|Удалено из #|Вода #|По записям:).*\n?", "", answer).rstrip()
                if day_line and water_day:
                    day_line = re.sub(r"Записано воды [\d.]+ / [\d.]+ л", f"Записано воды {water_day} л", day_line)
                answer = body + "\n\n" + "\n".join(receipts + ([day_line] if day_line else []))
            if nudge is not None:
                messages = [m for m in messages if m is not nudge]
            return answer, messages

        results: list = [None] * len(tool_calls)
        # Вода раньше еды: status_bar log_food иначе считался без воды этого же пакета,
        # и модель пересказывала «вода не записана» сразу после записи воды.
        for idx in sorted(range(len(tool_calls)), key=lambda i: tool_calls[i]["function"]["name"] != "log_water"):
            call = tool_calls[idx]
            key = _call_key(call)
            if key in failed:
                # Модель долбит упавший вызов (12 раз food_lookup по лежащему сервису): не исполняем повторно
                result = json.dumps({"error": (
                    f"Вызов {key[0]} с этими же аргументами уже завершился ошибкой в этом ходе: {failed[key]}. "
                    "Повтор не поможет: измени аргументы или скажи человеку, что пошло не так.")}, ensure_ascii=False)
                log.info("tool %s(%s) -> подавлен повтор упавшего вызова: %s",
                         key[0], _short(call["function"].get("arguments")), _short(failed[key]))
                results[idx] = result
                continue
            if key in logged_food:
                # Модель после успешной записи забыла о ней и шлёт ту же запись снова (дубль в журнале)
                log.warning("повтор %s с теми же аргументами в одном ходе подавлен", key[0])
                results[idx] = logged_food[key]
                continue
            results[idx] = await _run_one(call, dispatch)
            err = _error_text(results[idx])
            name = call["function"]["name"]
            try:
                args = _tool_arguments(call)
            except ValueError:
                args = None
            if key and err is not None:
                failed[key] = err
            elif err is None and args is not None and _is_write(name, args):
                wrote = True
                if name in ("log_food", "log_water") and (args.get("action") or "add") == "add":
                    food_wrote = food_wrote or name == "log_food"
                    logged_food[key] = json.dumps({
                        "already_logged": True, "note": "Эта запись уже сделана в этом ходе, повтор не выполнен. "
                        f"Не вызывай {name} снова: ответь человеку."}, ensure_ascii=False)
                line, day = _receipt(name, args, results[idx])
                if line:
                    receipts.append(line)
                if name == "log_food" and args.get("action") == "delete":
                    logged_food.clear()  # удалённое можно записать заново теми же аргументами
                    day_line = None      # итог дня до удаления уже неверен
                day_line = day or day_line
                if name == "log_water" and line and (w := re.search(r"за день ([\d.]+ / [\d.]+) л", line)):
                    water_day = w[1]  # итог дня из log_food считался до этой воды
        for call, result in zip(tool_calls, results, strict=True):
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": result,
            })
        if food_wrote and nudge is not None:
            # «В этом ходе нет записи» уже неправда: модель, видя её, повторяет все записи заново
            messages = [m for m in messages if m is not nudge]

    # Текст при tool_calls — предварительный: он написан ДО результатов
    # последней проверки. Выдавать его как итог (например, «это плато»)
    # при исчерпании лимита нельзя, даже если он непустой.
    log.warning("цикл вызова инструментов завершён без ответа (лимит итераций %d)", max_iters)
    answer = ("Не удалось завершить проверку данных и подготовить итоговый ответ. "
              "Перед повтором записи проверьте журнал: часть действий могла выполниться.")
    if nudge is not None:
        messages = [m for m in messages if m is not nudge]
    messages.append({"role": "assistant", "content": answer})
    return answer, messages


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    from unittest.mock import patch

    # chat() пишет в llm_calls: БД строго временная, ДО первого обращения к health_core.db
    # (его DB_PATH считается при импорте; присваиваем и явно на случай раннего импорта).
    os.environ["HEALTH_DB"] = str(Path(tempfile.mkdtemp()) / "health.db")
    import health_core.db as db
    db.DB_PATH = Path(os.environ["HEALTH_DB"])
    assert db.DB_PATH != db.DEFAULT_DB_PATH, db.DB_PATH
    _c = db.connect()
    db.migrate(_c)
    _c.execute("INSERT INTO users(telegram_user_id, created_at) VALUES (777, '2026-08-20 00:00:00')")
    _c.commit()
    _c.close()
    from plugin import tools as _plugin_tools

    def _usage_rows() -> list:
        c = db.connect()
        try:
            return c.execute("SELECT * FROM llm_calls ORDER BY id").fetchall()
        finally:
            c.close()

    PROVIDERS: list[Provider] = [
        {"base_url": "https://p1.example/v1", "api_key_env": "TEST_KEY_1", "model": "model-1"},
        {"base_url": "https://p2.example/v1", "api_key_env": "TEST_KEY_2", "model": "model-2"},
    ]

    def _msg(**kw) -> dict:
        base = {"role": "assistant", "content": None, "tool_calls": None}
        base.update(kw)
        return base

    def _resp(status: int, message: dict | None = None, error: dict | None = None) -> dict:
        if message is not None:
            return {"status": status, "body": {"choices": [{"message": message}]}}
        return {"status": status, "body": error or {"error": "boom"}}

    async def main() -> None:
        _KEY_STATES.clear()
        _ROTATION_INDEX.clear()
        os.environ["TEST_KEY_1"] = "k1"
        os.environ["TEST_KEY_2"] = "k2"

        async with aiohttp.ClientSession() as session:

            # --- 1. успешный ответ без tool_calls с первого провайдера ---
            queue = [_resp(200, _msg(content="привет"))]

            async def _post_ok(session, url, headers, payload, timeout_s=None):
                r = queue.pop(0)
                return r["status"], r["body"]

            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "hi"}], [], PROVIDERS, lambda n, a: "{}")
                assert text == "привет", text
                assert msgs[-1]["content"] == "привет"
            print("OK: 1) успешный ответ без tool_calls")

            # --- 2. первый провайдер 429 -> фолбэк на второй ---
            queue = [_resp(429, error={"error": "rate limited"}), _resp(200, _msg(content="ответ от второго"))]
            calls_seen = []

            async def _post_fallback(session, url, headers, payload, timeout_s=None):
                calls_seen.append(url)
                r = queue.pop(0)
                return r["status"], r["body"]

            with patch(__name__ + "._post", _post_fallback):
                message = await chat(session, [{"role": "user", "content": "hi"}], [], PROVIDERS)
                assert message["content"] == "ответ от второго", message
                assert len(calls_seen) == 2, calls_seen
            print("OK: 2) 429 у первого -> фолбэк на второго")

            # --- 2b. ротация ключей внутри одного провайдера при 429 ---
            _KEY_STATES.clear()
            os.environ["MULTI_KEYS"] = "key_alpha,key_beta"
            multi_provider: list[Provider] = [
                {"base_url": "https://multi.example/v1", "api_key_env": "MULTI_KEYS", "model": "gemini-multi"}
            ]
            auth_seen = []

            async def _post_multi_keys(session, url, headers, payload, timeout_s=None):
                auth_seen.append(headers.get("Authorization"))
                if len(auth_seen) == 1:
                    return 429, {"error": {"message": "Resource exhausted", "details": [{"retryDelay": "10s"}]}}
                return 200, {"choices": [{"message": _msg(content="ответ со второго ключа")}]}

            with patch(__name__ + "._post", _post_multi_keys):
                msg_rot = await chat(session, [{"role": "user", "content": "hi"}], [], multi_provider)
                assert msg_rot["content"] == "ответ со второго ключа", msg_rot
                assert len(auth_seen) == 2, auth_seen
                assert "key_alpha" in auth_seen[0] and "key_beta" in auth_seen[1], auth_seen
            print("OK: 2b) ротация ключей: первый ключ 429 -> второй ключ той же модели отработал успешно")

            # --- 2c. Anthropic Messages: перевод запроса и ответа ---
            _KEY_STATES.clear()
            os.environ["ANTH_KEY"] = "key_anth"
            anth_provider: list[Provider] = [
                {"base_url": "https://anth.example/claude", "api_key_env": "ANTH_KEY", "model": "claude-x", "api": "anthropic"}
            ]
            anth_seen = {}

            async def _post_anth(session, url, headers, payload, timeout_s=None):
                anth_seen.update(url=url, headers=headers, payload=payload)
                return 200, {"content": [{"type": "text", "text": "ок"},
                                         {"type": "tool_use", "id": "tu1", "name": "log_water", "input": {"ml": 250}}],
                             "usage": {"input_tokens": 7, "output_tokens": 3}}

            anth_msgs = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "выпил"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{\"x\": 1}"}},
                    {"id": "c2", "type": "function", "function": {"name": "b", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "r1"},
                {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            ]
            anth_tools = [{"type": "function", "function": {"name": "a", "description": "d", "parameters": {"type": "object"}}}]
            with patch(__name__ + "._post", _post_anth):
                m = await chat(session, anth_msgs, anth_tools, anth_provider)
            pl = anth_seen["payload"]
            assert anth_seen["url"] == "https://anth.example/claude/v1/messages", anth_seen["url"]
            assert anth_seen["headers"]["anthropic-version"] and pl["system"] == "sys" and pl["max_tokens"] > 0, pl
            assert [x["role"] for x in pl["messages"]] == ["user", "assistant", "user"], pl["messages"]
            assert [b["type"] for b in pl["messages"][1]["content"]] == ["tool_use", "tool_use"], pl["messages"][1]
            assert [b["tool_use_id"] for b in pl["messages"][2]["content"]] == ["c1", "c2"], pl["messages"][2]
            assert pl["tools"][0]["input_schema"] == {"type": "object"} and pl["tool_choice"] == {"type": "auto"}, pl
            assert m["content"] == "ок" and m["tool_calls"][0]["function"]["name"] == "log_water", m
            assert json.loads(m["tool_calls"][0]["function"]["arguments"]) == {"ml": 250}, m
            print("OK: 2c) Anthropic Messages: system/tool_use/tool_result и ответ переведены в формат OpenAI")

            # --- 3. все провайдеры упали -> RuntimeError с перечислением ---
            queue = [_resp(500, error={"error": "server1 down"}), _resp(503, error={"error": "server2 down"})]

            async def _post_all_fail(session, url, headers, payload, timeout_s=None):
                r = queue.pop(0)
                return r["status"], r["body"]

            with patch(__name__ + "._post", _post_all_fail):
                try:
                    await chat(session, [{"role": "user", "content": "hi"}], [], PROVIDERS)
                    assert False, "должен был бросить RuntimeError"
                except RuntimeError as exc:
                    assert "model-1" in str(exc) and "model-2" in str(exc), str(exc)
                    assert "500" in str(exc) and "503" in str(exc), str(exc)
            print("OK: 3) все провайдеры упали -> RuntimeError с перечислением")

            # --- 4. один tool_call исполняется, результат уходит role=tool, второй запрос даёт финальный текст ---
            tc = {"id": "call_1", "type": "function", "function": {"name": "log_food", "arguments": '{"kcal": 100}'}}
            queue = [
                _resp(200, _msg(content=None, tool_calls=[tc])),
                _resp(200, _msg(content="готово, записал")),
            ]

            def _dispatch_ok(name, args):
                assert name == "log_food" and args == {"kcal": 100}, (name, args)
                return json.dumps({"ok": True})

            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "запиши"}], [{"type": "function"}],
                                             PROVIDERS, _dispatch_ok)
                assert text == "готово, записал", text
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                assert len(tool_msgs) == 1, tool_msgs
                assert tool_msgs[0]["tool_call_id"] == "call_1", tool_msgs[0]
                assert tool_msgs[0]["content"] == '{"ok": true}', tool_msgs[0]
            print("OK: 4) tool_call исполняется, результат в messages ролью tool, второй запрос даёт финал")

            # --- 5. битый JSON в arguments не роняет цикл ---
            tc_bad = {"id": "call_2", "type": "function", "function": {"name": "log_food", "arguments": "{not json"}}
            queue = [
                _resp(200, _msg(content=None, tool_calls=[tc_bad])),
                _resp(200, _msg(content="разобрался")),
            ]

            def _dispatch_should_not_be_called(name, args):
                raise AssertionError("dispatch не должен вызываться на битом JSON")

            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "запиши"}], [{"type": "function"}],
                                             PROVIDERS, _dispatch_should_not_be_called)
                assert text == "разобрался", text
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                assert len(tool_msgs) == 1, tool_msgs
                error_payload = json.loads(tool_msgs[0]["content"])
                assert "error" in error_payload, error_payload
            print("OK: 5) битый JSON в arguments -> результат инструмента с ключом error, ход не падает")

            # --- 5b. исключение в dispatch -> error как результат инструмента, ход не падает ---
            queue = [
                _resp(200, _msg(content=None, tool_calls=[tc])),
                _resp(200, _msg(content="ок")),
            ]

            def _dispatch_raises(name, args):
                raise TypeError("boom")

            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "запиши"}], [{"type": "function"}],
                                             PROVIDERS, _dispatch_raises)
                assert text == "ок", text
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                assert "TypeError: boom" in json.loads(tool_msgs[0]["content"])["error"], tool_msgs
            print("OK: 5b) исключение в dispatch -> error в результате инструмента, ход не падает")

            # --- 6. зацикливание на tool_calls обрывается по max_iters ---
            tc_loop = {"id": "call_x", "type": "function", "function": {"name": "noop", "arguments": "{}"}}

            async def _post_infinite_tool_calls(session, url, headers, payload, timeout_s=None):
                return 200, {"choices": [{"message": _msg(content=None, tool_calls=[tc_loop])}]}

            with patch(__name__ + "._post", _post_infinite_tool_calls):
                text, msgs = await run_loop(session, [{"role": "user", "content": "зациклись"}], [{"type": "function"}],
                                             PROVIDERS, lambda n, a: "{}", max_iters=3)
                assert isinstance(text, str) and text, text
                assert "Не удалось завершить проверку" in text, text
            print("OK: 6) max_iters обрывает зацикливание и возвращает строку, а не виснет")

            # --- 6b. «Записал» без log_* -> один повтор с поправкой, поправка в историю не идёт ---
            replies = iter(["Записал завтрак.", "Ничего не записано."])
            sent = []

            async def _post_claim(session, url, headers, payload, timeout_s=None):
                sent.append(payload["messages"])
                return 200, {"choices": [{"message": _msg(content=next(replies))}]}

            with patch(__name__ + "._post", _post_claim):
                text, msgs = await run_loop(session, [{"role": "user", "content": "завтрак"}], [{"type": "function"}],
                                             PROVIDERS, lambda n, a: "{}")
                assert text == "Ничего не записано." and len(sent) == 2, (text, len(sent))
                assert "[Система]" in sent[1][-1]["content"], sent[1][-1]
                assert not any("[Система]" in str(m.get("content")) or m.get("content") == "Записал завтрак." for m in msgs), msgs
            print("OK: 6b) ответ «записал» без log_* получает один повтор, ложный ответ и поправка не попадают в историю")

            # --- 6c. повтор с поправкой снова врёт -> человеку текст кода ---
            replies = iter(["**Записал завтрак.**", "Записано."])
            sent.clear()
            with patch(__name__ + "._post", _post_claim):
                text, msgs = await run_loop(session, [{"role": "user", "content": "завтрак"}], [{"type": "function"}],
                                             PROVIDERS, lambda n, a: "{}")
                assert text == _NOT_WRITTEN and len(sent) == 2, (text, len(sent))
                assert msgs[-1]["content"] == _NOT_WRITTEN, msgs[-1]
            print("OK: 6c) вторая ложная «запись» заменяется честным текстом кода")

            # --- 6c2. поправка не попадает в историю и на пути дедлайна/лимита ---
            replies = iter(["Записал завтрак."])
            sent.clear()
            with patch(__name__ + "._post", _post_claim):
                text, msgs = await run_loop(session, [{"role": "user", "content": "завтрак"}], [{"type": "function"}],
                                             PROVIDERS, lambda n, a: "{}", deadline_s=0)
                assert text.startswith("Не удалось завершить"), text
                assert not any("[Система]" in str(m.get("content")) for m in msgs), msgs
            print("OK: 6c2) поправка не попадает в историю при выходе по дедлайну")

            # --- 6d. что считается заявкой и записью ---
            for s in ("Могу внести в план?", "Записать как съеденное?", "Записано воды 0.7 / 2.6 л.",
                      "записанное питание неполное", "Ты записал 2 яйца вчера.",
                      "Питание сегодня не записано.", "Ничего не записано.", "Ничего не записала."):
                assert not _CLAIMS_WRITE.search(s), s
            for s in ("Записал завтрак.", "**Записано.**", "Внёс покупку.", "Добавил в запас:",
                      "✅ **Завтрак 10:00**\n3 яйца + 650 мл воды — записано."):
                assert _CLAIMS_WRITE.search(s), s
            assert _DENIES_WRITE.search("Еду в этом ходе не записывал — про неё речи не было.")
            assert _is_write("pharma", {"action": "restock"}) and not _is_write("pharma", {"action": "status"})
            assert _is_write("food_lookup", {"action": "remember"}) and not _is_write("food_lookup", {"action": "match"})
            assert _is_write("log_water", {"ml": 300}) and not _is_write("log_water", {"action": "list"})
            assert not _is_write("get_day_summary", {})

            tc_list = {"id": "c_l", "type": "function", "function": {"name": "log_water", "arguments": '{"action": "list"}'}}
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_list])),
                     _resp(200, _msg(content="Записал воду.")), _resp(200, _msg(content="Ничего не записано."))]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "вода"}], [{"type": "function"}],
                                         PROVIDERS, lambda n, a: '{"entries": []}')
                assert text == "Ничего не записано.", text
            print("OK: 6d) «внести/записать?» и статус-бар не заявка; list не запись; pharma restock - запись")

            # --- 6e. успешный log_food -> строка записи и итог дня из результата, не от модели ---
            tc_food = {"id": "c_f", "type": "function", "function": {"name": "log_food", "arguments": '{"items": []}'}}
            food_res = json.dumps({"food_log_id": 479, "items": [{"name": "Хлеб", "kcal": 126.3}],
                                   "status_bar": "Сегодня 20.11.\nПо записям: съедено 126 / Б 4.\nТренд"},
                                  ensure_ascii=False)
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_food])), _resp(200, _msg(content="Записал хлеб."))]
            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "хлеб"}], [{"type": "function"}],
                                             PROVIDERS, lambda n, a: food_res)
                assert text == "Записал хлеб.\n\nЗапись в журнале #479: Хлеб 126 ккал.\nПо записям: съедено 126 / Б 4.", text
                assert msgs[-1]["content"] == "Записал хлеб.", msgs[-1]  # квитанции в историю не идут
            print("OK: 6e) после log_food к ответу добавлены #id, ккал и итог дня из базы")

            # --- 6f. отчёт о съеденном без log_food: любая формулировка «готово» ловится по состоянию хода ---
            sent.clear()
            replies = iter(["Готово! Омлет ~320 ккал.", "Омлет ~320 ккал, всё учла."])
            with patch(__name__ + "._post", _post_claim):
                text, _ = await run_loop(session, [{"role": "user", "content": "съела омлет"}], [{"type": "function"}],
                                         PROVIDERS, lambda n, a: "{}", expect_food_write=True)
                assert len(sent) == 2 and text.endswith(_FOOD_NOT_LOGGED), (text, len(sent))
            for ok in ("Записать как завтрак?", "Ничего не записала.", "Не записал: ошибка базы."):
                replies = iter([ok])
                sent.clear()
                with patch(__name__ + "._post", _post_claim):
                    text, _ = await run_loop(session, [{"role": "user", "content": "съела омлет"}], [{"type": "function"}],
                                             PROVIDERS, lambda n, a: "{}", expect_food_write=True)
                    assert text == ok and len(sent) == 1, (text, len(sent))
            # вода не заменяет приём пищи
            tc_w = {"id": "c_w", "type": "function", "function": {"name": "log_water", "arguments": '{"ml": 300}'}}
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_w])), _resp(200, _msg(content="Омлет 320 ккал.")),
                     _resp(200, _msg(content="Омлет 320 ккал."))]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "съела омлет"}], [{"type": "function"}],
                                         PROVIDERS, lambda n, a: '{"water_id": 1}', expect_food_write=True)
                assert _FOOD_NOT_LOGGED in text, text
            # еда и вода одним пакетом: вода исполняется первой, ответы остаются при своих tool_call_id
            order = []
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_food, tc_w])), _resp(200, _msg(content="ок"))]
            with patch(__name__ + "._post", _post_ok):
                _, msgs = await run_loop(session, [{"role": "user", "content": "привет"}], [{"type": "function"}],
                                         PROVIDERS, lambda n, a: order.append(n) or json.dumps({"tool": n}))
            assert order == ["log_water", "log_food"], order
            # запись прошла, потом легли все модели: ход сохраняется, повтор сообщения не нужен
            _KEY_STATES.clear()
            first = [True]

            async def _post_then_down(session, url, headers, payload, timeout_s=None):
                if first.pop() if first else False:
                    return 200, {"choices": [{"message": _msg(content=None, tool_calls=[tc_food])}]}
                return 500, {"error": "down"}

            with patch(__name__ + "._post", _post_then_down):
                text_d, msgs_d = await run_loop(session, [{"role": "user", "content": "съела омлет"}],
                                                [{"type": "function"}], PROVIDERS, lambda n, a: '{"food_log_id": 9}')
            assert "уже в базе" in text_d and [m["role"] for m in msgs_d][-2:] == ["tool", "assistant"], msgs_d
            _KEY_STATES.clear()
            assert {m["tool_call_id"]: m["content"] for m in msgs if m["role"] == "tool"} == {
                "c_f": '{"tool": "log_food"}', "c_w": '{"tool": "log_water"}'}, msgs
            print("OK: 6f) отчёт о еде без log_food: повтор, затем честная пометка; вопрос/отказ не трогаем")

            # --- 6g. повтор требует log_food принудительно, и модель его вызывает ---
            tools_f = [{"type": "function", "function": {"name": "log_food", "parameters": {"type": "object"}}}]
            seq = iter([_msg(content="Готово! Омлет 320 ккал."), _msg(content=None, tool_calls=[tc_food]),
                        _msg(content="Записал.")])
            choices = []

            async def _post_force(session, url, headers, payload, timeout_s=None):
                choices.append(payload.get("tool_choice"))
                return 200, {"choices": [{"message": next(seq)}]}

            with patch(__name__ + "._post", _post_force):
                text, _ = await run_loop(session, [{"role": "user", "content": "съела омлет"}], tools_f,
                                         PROVIDERS, lambda n, a: food_res, expect_food_write=True)
                assert choices == ["auto", {"type": "function", "function": {"name": "log_food"}}, "auto"], choices
                assert "Запись в журнале #479" in text, text

            # провайдер отверг принудительный tool_choice -> обычный запрос, ход не падает
            seq = iter([_msg(content="Готово! Омлет 320 ккал."), None, _msg(content=None, tool_calls=[tc_food]),
                        _msg(content="Записал.")])

            async def _post_reject(session, url, headers, payload, timeout_s=None):
                m = next(seq)
                if m is None:
                    return 400, {"error": "tool_choice not supported"}
                return 200, {"choices": [{"message": m}]}

            with patch(__name__ + "._post", _post_reject):
                text, _ = await run_loop(session, [{"role": "user", "content": "съела омлет"}], tools_f,
                                         [PROVIDERS[0]], lambda n, a: food_res, expect_food_write=True)
                assert "Запись в журнале #479" in text, text
            print("OK: 6g) повтор принудительно требует log_food; отказ провайдера не срывает ход")

            # --- 6h. к результату приклеены правила инструмента: JSON всё равно читается ---
            rules = TOOL_RULES_MARK + "log_food]\nправила"
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_food])), _resp(200, _msg(content="Записал хлеб."))]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "хлеб"}], [{"type": "function"}],
                                         PROVIDERS, lambda n, a: food_res + rules)
                assert "Запись в журнале #479" in text, text
            # ошибка с правилами - не запись: «записал» после неё ловится
            err_res = json.dumps({"error": "нет КБЖУ"}, ensure_ascii=False) + rules
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_food])), _resp(200, _msg(content="Записал хлеб.")),
                     _resp(200, _msg(content="Ничего не записано."))]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "съел хлеб"}], [{"type": "function"}],
                                         PROVIDERS, lambda n, a: err_res, expect_food_write=True)
                assert text == "Ничего не записано.", text
            # тот же log_food дважды в одном ходе исполняется один раз
            calls = []

            def _count(n, a):
                calls.append(n)
                return food_res + rules

            tc_food2 = {**tc_food, "id": "c_f2"}
            queue = [_resp(200, _msg(content=None, tool_calls=[tc_food])),
                     _resp(200, _msg(content=None, tool_calls=[tc_food2])), _resp(200, _msg(content="Записал."))]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "хлеб"}], [{"type": "function"}],
                                         PROVIDERS, _count)
                assert calls == ["log_food"] and text.count("Запись в журнале") == 1, (calls, text)
            print("OK: 6h) правила в результате не мешают разбору; ошибка не запись; дубль log_food подавлен")

            # --- 6i. удаление видно человеку; после него та же запись исполняется заново ---
            tc_del = {"id": "c_d", "type": "function", "function": {
                "name": "log_food", "arguments": '{"action": "delete", "food_log_id": 479}'}}
            del_res = json.dumps({"food_log_id": 479, "deleted": [{"name": "Сардина", "grams": 200.0}]},
                                 ensure_ascii=False)
            calls = []

            def _edit(n, a):
                calls.append(a.get("action") or "add")
                return del_res if a.get("action") == "delete" else food_res

            queue = [_resp(200, _msg(content=None, tool_calls=[tc_food])),
                     _resp(200, _msg(content=None, tool_calls=[tc_del])),
                     _resp(200, _msg(content=None, tool_calls=[tc_food2])), _resp(200, _msg(content="Исправил."))]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "поправь"}], [{"type": "function"}],
                                         PROVIDERS, _edit)
                assert calls == ["add", "delete", "add"], calls
                assert "Удалено из #479: Сардина 200 г." in text, text
            print("OK: 6i) удаление в квитанции; повторная запись после удаления не подавляется")

            # --- 7. reasoning с промежуточного хода tool_calls не протекает в
            # уведомление о пустом финальном ответе (утечка chain-of-thought) ---
            queue = [
                _resp(200, _msg(content=None, reasoning_content="думаю над вызовом...", tool_calls=[tc])),
                _resp(200, _msg(content="")),  # финал: пусто, без reasoning
                _resp(200, _msg(content="")),  # и повтор пуст
            ]
            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "запиши"}], [{"type": "function"}],
                                             PROVIDERS, _dispatch_ok)
                assert "Модель не подготовила ответ" in text and "думаю" not in text, text
                assert msgs[-1]["content"] == text, msgs[-1]
            print("OK: 7) пустой финал заменён уведомлением, reasoning не раскрывается")

            # --- 7b. пустой ответ -> один повтор; пустое сообщение в историю не попадает ---
            sent_e = []
            for label, replies_e, want, n_req in (("а", ["", "ответ"], "ответ", 2),
                                                  ("б", ["", "  "], "Модель не подготовила ответ", 2)):
                replies_it = iter(replies_e)
                sent_e.clear()

                async def _post_empty(session, url, headers, payload, timeout_s=None):
                    sent_e.append(payload["messages"])
                    return 200, {"choices": [{"message": _msg(content=next(replies_it))}]}

                with patch(__name__ + "._post", _post_empty):
                    text, msgs = await run_loop(session, [{"role": "user", "content": "привет"}], [],
                                                PROVIDERS, lambda n, a: "{}")
                    assert want in text and len(sent_e) == n_req, (label, text, len(sent_e))
                    assert sent_e[1][-1]["role"] == "user", sent_e[1][-1]
                    assert [m["content"] for m in msgs if m["role"] == "assistant"] == [text], msgs
            print("OK: 7b) пустой ответ получает один повтор; два пустых -> заглушка")

            # --- 7c. 503 «not available for this key» -> кулдаун ключа не меньше 3500 с ---
            _KEY_STATES.clear()
            queue = [_resp(503, error={"error": {"message": "This model is not available for this key."}}),
                     _resp(200, _msg(content="со второго"))]
            with patch(__name__ + "._post", _post_ok):
                message = await chat(session, [{"role": "user", "content": "hi"}], [], PROVIDERS)
                assert message["content"] == "со второго", message
            assert _get_key_state("k1", model="model-1").cooldown_until >= time.time() + 3500
            print("OK: 7c) 503 not available for this key -> кулдаун ключа около часа, переход дальше")

            # --- 8. устаревший снимок healthy_keys не обрывает провайдера
            # раньше времени: оба изначально здоровых ключа 429 в рамках
            # ОДНОГО запроса, третий (изначально остывающий, но уже отпустивший)
            # должен быть опробован, а не молча пропущен ---
            _KEY_STATES.clear()
            os.environ["TRIPLE_KEYS"] = "key_a,key_b,key_c"
            triple_provider: list[Provider] = [
                {"base_url": "https://triple.example/v1", "api_key_env": "TRIPLE_KEYS", "model": "gemini-triple"}
            ]
            # key_c был на кулдауне, но он уже истёк к началу этого запроса.
            _get_key_state("key_c", model="gemini-triple").cooldown_until = time.time() - 1
            seen = []

            async def _post_triple(session, url, headers, payload, timeout_s=None):
                seen.append(headers.get("Authorization"))
                if len(seen) <= 2:
                    return 429, {"error": {"message": "quota", "details": [{"retryDelay": "60s"}]}}
                return 200, {"choices": [{"message": _msg(content="ответ с третьего ключа")}]}

            with patch(__name__ + "._post", _post_triple):
                msg_triple = await chat(session, [{"role": "user", "content": "hi"}], [], triple_provider)
                assert msg_triple["content"] == "ответ с третьего ключа", (msg_triple, seen)
                assert len(seen) == 3, seen
            print("OK: 8) устаревший снимок healthy_keys не пропускает отпустивший ключ")

            # --- 8b. провайдер с одним ключом на кулдауне пропускается, пока есть живой ---
            _KEY_STATES.clear()
            duo = [{"base_url": "https://slow.example/v1", "api_keys": ["k_slow"], "model": "slow"},
                   {"base_url": "https://fast.example/v1", "api_keys": ["k_fast"], "model": "fast"}]
            _get_key_state("k_slow", model="slow").cooldown_until = time.time() + 300
            hit = []

            async def _post_duo(session, url, headers, payload, timeout_s=None):
                hit.append(payload["model"])
                return 200, {"choices": [{"message": _msg(content=payload["model"])}]}

            with patch(__name__ + "._post", _post_duo):
                assert (await chat(session, [{"role": "user", "content": "hi"}], [], duo))["content"] == "fast"
                _get_key_state("k_fast", model="fast").cooldown_until = time.time() + 300
                # остывают все -> пробуем по порядку, а не отказываем
                assert (await chat(session, [{"role": "user", "content": "hi"}], [], duo))["content"] == "slow"
            assert hit == ["fast", "slow"], hit
            _KEY_STATES.clear()
            print("OK: 8b) провайдер, у которого все ключи на кулдауне, пропускается")

            # --- 9. Bug 1: сохранение thought_signature и других полей в clean_messages ---
            tc_with_ts = {
                "id": "call_gemini",
                "type": "function",
                "function": {"name": "log_water", "arguments": '{"ml": 250}'},
                "thought_signature": "gemini_ts_token_123",
            }
            assistant_with_ts = {
                "role": "assistant",
                "content": None,
                "tool_calls": [tc_with_ts],
                "thought_signature": "gemini_ts_msg_token",
                "extra_content": "some_extra_data",
                "reasoning": "внутренние мысли",
                "refusal": None,
            }
            payloads_received = []

            async def _post_inspect_payload(session, url, headers, payload, timeout_s=None):
                payloads_received.append(payload)
                return 200, {"choices": [{"message": _msg(content="финал")}]}

            with patch(__name__ + "._post", _post_inspect_payload):
                await chat(session, [{"role": "user", "content": "запиши воду"}, assistant_with_ts], [], PROVIDERS)
                assert len(payloads_received) == 1
                sent_msgs = payloads_received[0]["messages"]
                sent_assistant = sent_msgs[1]
                assert sent_assistant["thought_signature"] == "gemini_ts_msg_token", sent_assistant
                assert sent_assistant["extra_content"] == "some_extra_data", sent_assistant
                assert sent_assistant["tool_calls"][0]["thought_signature"] == "gemini_ts_token_123", sent_assistant
                assert "reasoning" not in sent_assistant and "refusal" not in sent_assistant, sent_assistant
            print("OK: 9) thought_signature и extra_content сохраняются в clean_messages")

            # --- 10. Bug 2: конвертация чужих tool_calls без thought_signature перед запросом к Google ---
            google_provider: list[Provider] = [
                {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "api_key_env": "TEST_KEY_1", "model": "gemini-3.5-flash-lite"}
            ]
            foreign_tc = {"id": "gpt_call_1", "type": "function", "function": {"name": "log_weight", "arguments": '{"kg": 75}'}}
            history_with_gpt = [
                {"role": "user", "content": "запиши вес"},
                {"role": "assistant", "content": None, "tool_calls": [foreign_tc]},
                {"role": "tool", "tool_call_id": "gpt_call_1", "content": '{"ok": true}'},
            ]
            google_payloads = []

            async def _post_google(session, url, headers, payload, timeout_s=None):
                google_payloads.append(payload)
                return 200, {"choices": [{"message": _msg(content="вес записан")}]}

            with patch(__name__ + "._post", _post_google):
                resp = await chat(session, history_with_gpt, [], google_provider)
                assert resp["content"] == "вес записан"
                assert len(google_payloads) == 1
                sent_msgs = google_payloads[0]["messages"]
                assert not any(m.get("tool_calls") for m in sent_msgs), sent_msgs
                assert not any(m.get("role") == "tool" for m in sent_msgs), sent_msgs
                assert "log_weight" in sent_msgs[1]["content"]
                assert sent_msgs[2]["role"] == "user"
                assert "log_weight" in sent_msgs[2]["content"]
                assert '{"ok": true}' in sent_msgs[2]["content"]
            print("OK: 10) чужие tool_calls конвертируются в текст перед отправкой в Google Gemini")

            # --- 11. Bug 2 (fallback): HTTP 400 с thought_signature от Google перезапрашивается со сконвертированными tool_calls ---
            google_400_calls = []

            async def _post_google_400_then_ok(session, url, headers, payload, timeout_s=None):
                google_400_calls.append(payload)
                if len(google_400_calls) == 1:
                    return 400, {"error": {"message": "Function call is missing a thought_signature in functionCall parts."}}
                return 200, {"choices": [{"message": _msg(content="успешно после 400")}]}

            with patch(__name__ + "._post", _post_google_400_then_ok):
                ts_msg = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [tc_with_ts],
                    "thought_signature": "corrupted_sig",
                }
                hist_400 = [
                    {"role": "user", "content": "запиши"},
                    ts_msg,
                    {"role": "tool", "tool_call_id": "call_gemini", "content": '{"ok": true}'},
                ]
                resp_400 = await chat(session, hist_400, [], google_provider)
                assert resp_400["content"] == "успешно после 400"
                assert len(google_400_calls) == 2
                assert google_400_calls[0]["messages"][1].get("tool_calls")
                assert not any(m.get("tool_calls") for m in google_400_calls[1]["messages"])
            print("OK: 11) HTTP 400 thought_signature от Google успешно перезапрашивается с конвертацией в текст")

            # --- 12. повтор упавшего вызова (те же аргументы, другой порядок ключей) не исполняется ---
            def _tcw(i: int, args: str) -> dict:
                return {"id": f"w{i}", "type": "function", "function": {"name": "log_water", "arguments": args}}

            queue = [
                _resp(200, _msg(tool_calls=[_tcw(1, '{"ml": 250, "note": "x"}')])),
                _resp(200, _msg(tool_calls=[_tcw(2, '{"note": "x", "ml": 250}')])),
                _resp(200, _msg(tool_calls=[_tcw(3, '{"ml":250,"note":"x"}'), _tcw(4, '{"ml": 300}')])),
                _resp(200, _msg(content="не вышло, скажу человеку")),
            ]
            ran: list = []

            def _dispatch_fails(name, args):
                ran.append(args)
                return json.dumps({"error": "БД недоступна"}, ensure_ascii=False)

            with patch(__name__ + "._post", _post_ok):
                text, msgs = await run_loop(session, [{"role": "user", "content": "выпил"}], [{"type": "function"}],
                                             PROVIDERS, _dispatch_fails)
                assert text == "не вышло, скажу человеку", text
                assert ran == [{"ml": 250, "note": "x"}, {"ml": 300}], ran  # 2 и 3 вызовы не исполнялись, другие аргументы - да
                tool_msgs = [m["content"] for m in msgs if m.get("role") == "tool"]
                assert len(tool_msgs) == 4, tool_msgs
                assert json.loads(tool_msgs[0]) == {"error": "БД недоступна"}, tool_msgs[0]
                for suppressed in (tool_msgs[1], tool_msgs[2]):
                    err = json.loads(suppressed)["error"]
                    assert "уже завершился ошибкой" in err and "БД недоступна" in err and "Повтор не поможет" in err, err
                assert json.loads(tool_msgs[3]) == {"error": "БД недоступна"}, tool_msgs[3]
            print("OK: 12) повтор упавшего вызова подавлен, модель получила пояснение с исходной ошибкой, ход завершён")

            # --- 13. успешная (и saved+warning) запись воды в одном ходе не повторяется ---
            for ok_result in ({"ok": True}, {"saved": True, "warning": "частично"}):
                queue = [
                    _resp(200, _msg(tool_calls=[_tcw(5, '{"ml": 250}'), _tcw(6, '{"ml": 250}')])),
                    _resp(200, _msg(tool_calls=[_tcw(7, '{"ml": 250}')])),
                    _resp(200, _msg(content="записал")),
                ]
                ran = []

                def _dispatch_saves(name, args, _r=ok_result):
                    ran.append(args)
                    return json.dumps(_r)

                with patch(__name__ + "._post", _post_ok):
                    text, msgs = await run_loop(session, [{"role": "user", "content": "выпил"}], [{"type": "function"}],
                                                 PROVIDERS, _dispatch_saves)
                    assert text == "записал", text
                    assert len(ran) == 1, ran
            print("OK: 13) повтор успешной записи воды (в том числе saved+warning) подавлен")

            # --- 14. llm_calls: usage, фолбэк-модель, отсутствие usage, NULL-пользователь ---
            _plugin_tools._CALLER_FALLBACK.set("777")
            _KEY_STATES.clear()  # кулдауны прошлых сценариев иначе пропускают model-1
            before = len(_usage_rows())
            queue = [
                _resp(500, error={"error": "down"}),
                {"status": 200, "body": {"choices": [{"message": _msg(content="привет")}],
                                         "usage": {"prompt_tokens": 123, "completion_tokens": 45}}},
            ]
            with patch(__name__ + "._post", _post_ok):
                text, _ = await run_loop(session, [{"role": "user", "content": "hi"}], [], PROVIDERS, lambda n, a: "{}")
            rows = _usage_rows()[before:]
            assert text == "привет" and len(rows) == 1, (text, [dict(r) for r in rows])
            r = rows[0]
            assert (r["model"], r["tokens_in"], r["tokens_out"], r["cost_usd"]) == ("model-2", 123, 45, None), dict(r)
            assert r["user_id"] == 1 and len(r["created_at"]) == 19, dict(r)

            _KEY_STATES.clear()  # 500 выше поставил model-1 на кулдаун, теперь её пропустили бы
            queue = [_resp(200, _msg(content="без usage"))]
            with patch(__name__ + "._post", _post_ok):
                await run_loop(session, [{"role": "user", "content": "hi"}], [], PROVIDERS, lambda n, a: "{}")
            r = _usage_rows()[-1]
            assert (r["model"], r["tokens_in"], r["tokens_out"]) == ("model-1", None, None), dict(r)

            _plugin_tools._CALLER_FALLBACK.set(None)
            queue = [_resp(200, _msg(content="аноним"))]
            with patch(__name__ + "._post", _post_ok):
                await run_loop(session, [{"role": "user", "content": "hi"}], [], PROVIDERS, lambda n, a: "{}")
            assert _usage_rows()[-1]["user_id"] is None, dict(_usage_rows()[-1])

            # одна строка на каждый ответ модели: tool_call + финал = 2
            before = len(_usage_rows())
            queue = [_resp(200, _msg(tool_calls=[tc])), _resp(200, _msg(content="готово"))]
            with patch(__name__ + "._post", _post_ok):
                await run_loop(session, [{"role": "user", "content": "hi"}], [{"type": "function"}], PROVIDERS, _dispatch_ok)
            assert len(_usage_rows()) - before == 2, len(_usage_rows()) - before
            print("OK: 14) llm_calls: токены, модель после фолбэка, NULL без usage, NULL без пользователя, по строке на ответ")

            # --- 15. сбой записи usage не ломает ход ---
            before = len(_usage_rows())
            queue = [_resp(200, _msg(content="ответ при сломанной БД"))]
            with patch(__name__ + "._post", _post_ok), patch("health_core.db.connect", side_effect=RuntimeError("disk")):
                text, _ = await run_loop(session, [{"role": "user", "content": "hi"}], [], PROVIDERS, lambda n, a: "{}")
            assert text == "ответ при сломанной БД", text
            assert len(_usage_rows()) == before
            print("OK: 15) исключение при записи llm_calls проглочено, ход вернул ответ")

        del os.environ["TEST_KEY_1"]
        del os.environ["TEST_KEY_2"]
        os.environ.pop("MULTI_KEYS", None)

        seen: list = []
        await _run_one({"function": {"name": "log_water", "arguments":
                        '{"ml": 5, "water_id": 0, "user_id": 0, "clear_day": false, "food_log_id": 7}'}},
                       lambda n, a: seen.append(a) or "{}")
        assert seen == [{"ml": 5, "clear_day": False, "food_log_id": 7}], seen
        print("OK: нулевые *_id от модели отбрасываются перед хендлером")

        print("=" * 60)
        print("ALL TESTS PASSED")
        print("=" * 60)

    asyncio.run(main())


async def check_balances(session: aiohttp.ClientSession, providers: list[Provider]) -> str:
    lines = []
    for p in providers:
        keys = get_provider_keys(p)
        if not keys:
            lines.append(f"❌ {p['model']}: нет ключей в {p.get('api_key_env')}")
            continue
            
        key = keys[0]
        url = f"{p['base_url'].rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        
        # openrouter native billing endpoint if applicable
        if "openrouter.ai" in url:
            try:
                auth_url = "https://openrouter.ai/api/v1/auth/key"
                async with session.get(auth_url, headers=headers, timeout=5) as r:
                    if r.status == 200:
                        data = await r.json()
                        remain = data.get("data", {}).get("limit_remaining")
                        if remain is not None:
                            lines.append(f"✅ {p['model']}: баланс {remain:.3f} USD")
                            continue
            except Exception:
                pass

        # Google Gemini API
        if "generativelanguage.googleapis.com" in url:
            lines.append(f"✅ {p['model']}: квоты Google проверяются в Cloud Console (обычно free tier работает ок)")
            continue

        payload = {
            "model": p["model"],
            "messages": [{"role": "user", "content": "1"}],
            "max_tokens": 1
        }
        if p.get("api") == "anthropic":
            url, payload = _to_anthropic({**p, "max_tokens": 1}, payload["messages"], None)
            headers["anthropic-version"] = _ANTHROPIC_VERSION
        try:
            status, body = await _post(session, url, headers, payload, timeout_s=10.0)
            if status == 200:
                lines.append(f"✅ {p['model']}: API доступен (баланс в норме)")
            elif status == 402:
                lines.append(f"❌ {p['model']}: 402 Insufficient balance (кончились деньги)")
            elif status in (401, 403):
                lines.append(f"❌ {p['model']}: {status} Неверный ключ или отказ в доступе")
            elif status == 429:
                lines.append(f"⚠️ {p['model']}: 429 Превышен лимит запросов (Rate Limit)")
            else:
                lines.append(f"❓ {p['model']}: статус {status}")
        except Exception as e:
            lines.append(f"❌ {p['model']}: сетевая ошибка ({e})")
            
    return "\n".join(lines)

