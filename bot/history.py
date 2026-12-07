"""История диалога на пользователя в SQLite + обрезка окна (Docs/bot_design.md).

Своя таблица, свой CREATE TABLE IF NOT EXISTS — health_core/db.py не трогаем.
Соединение приходит снаружи (health_core.db.connect(), row_factory=Row).
"""
import json
import hashlib
import os
import re
import tempfile
from pathlib import Path

from health_core.config import load as _load_config, local_now

_DEFAULT_WINDOW = 20
_DEFAULT_CHARS = 8000
_SUMMARY_TAG = "[Сводка предыдущего разговора]"
_FOREIGN_IDENTITY = re.compile(r"\bя\s*[—,-]?\s*(?:claude|клод|chatgpt)|официальн\w*\s+cli|anthropic['’]s", re.IGNORECASE)

# Поля, которые понимают все провайдеры + thought_signature/extra_content (Gemini 3.x,
# без них она отвергает историю). Остальное (reasoning, refusal, annotations...) строгие
# провайдеры отвергают с 400.
_KEEP_KEYS = ("role", "content", "tool_calls", "tool_call_id", "name", "thought_signature", "extra_content")


def clean_message(m: dict) -> dict:
    return {k: v for k, v in m.items() if k in _KEEP_KEYS}


def _now_iso() -> str:
    # тот же формат, что и в plugin/tools.py._now_iso: "YYYY-MM-DD HH:MM:SS",
    # без 'T' — единообразие с остальной базой, хотя тут это отдельная таблица.
    return local_now().strftime("%Y-%m-%d %H:%M:%S")


def _bot_config() -> tuple[int, int]:
    # раздела bot: в config.yaml может не быть вовсе (пишется параллельно) —
    # тогда умолчания, без падения.
    cfg = _load_config().get("bot") or {}
    return (
        int(cfg.get("history_window", _DEFAULT_WINDOW)),
        int(cfg.get("history_chars", _DEFAULT_CHARS)),
    )


def _trim(rows: list, window: int, chars: int) -> list:
    """rows — в хронологическом порядке (старые первыми)."""
    tail = rows[-window:] if window > 0 else []
    total = sum(len(r["content"]) for r in tail)
    while tail and total > chars:
        total -= len(tail[0]["content"])
        tail = tail[1:]
    # Граница хода: список обязан начинаться с role "user". Иначе возможен
    # "tool" без своего предшествующего "assistant" с tool_calls в начале —
    # такой список провайдер отвергнет. Сдвигаемся вперёд до ближайшего "user".
    while tail and tail[0]["role"] != "user":
        tail = tail[1:]
    return tail


def load(conn, telegram_id: str) -> list[dict]:
    """Окно последних сообщений: до history_window штук И до history_chars символов,
    что жёстче, срезано строго по границе хода (см. _trim)."""
    window, chars = _bot_config()
    rows = conn.execute(
        "SELECT ts, role, content FROM ("
        "  SELECT ts, role, content, rowid FROM chat_history WHERE telegram_user_id=? "
        "  ORDER BY rowid DESC LIMIT ?"
        ") ORDER BY rowid ASC",
        (str(telegram_id), window if window > 0 else 0),
    ).fetchall()
    msgs = [json.loads(r["content"]) for r in _trim(rows, window, chars)]
    msgs = [m for m in msgs if not (str(m.get("content")).startswith(_SUMMARY_TAG)
                                   and _FOREIGN_IDENTITY.search(str(m.get("content"))))]
    # Сводка из /compact живёт за пределами окна - подтягиваем последнюю, если её в окне нет
    if not any(str(m.get("content")).startswith(_SUMMARY_TAG) for m in msgs):
        row = conn.execute(
            "SELECT content FROM chat_history WHERE telegram_user_id=? AND role='user' AND content LIKE ? "
            "ORDER BY rowid DESC LIMIT 1", (str(telegram_id), f"%{_SUMMARY_TAG}%")).fetchone()
        if row:
            summary = json.loads(row["content"])
            if not _FOREIGN_IDENTITY.search(str(summary.get("content"))):
                msgs.insert(0, summary)
    return msgs


def append(conn, telegram_id: str, message: dict) -> None:
    """message — dict формата OpenAI chat (role/content, возможны tool_calls /
    tool_call_id) — хранится сериализованным целиком, чтобы ничего не потерять."""
    conn.execute(
        "INSERT INTO chat_history(telegram_user_id, ts, role, content) VALUES (?, ?, ?, ?)",
        (str(telegram_id), _now_iso(), message.get("role", ""),
         json.dumps(clean_message(message), ensure_ascii=False)),
    )
    conn.commit()


def split(conn, telegram_id: str) -> tuple[list, list]:
    """(old, tail): tail - то, что load() отдаёт модели, old - всё более раннее.
    Строки с rowid, в хронологическом порядке."""
    rows = conn.execute(
        "SELECT rowid, ts, role, content FROM chat_history WHERE telegram_user_id=? ORDER BY rowid",
        (str(telegram_id),),
    ).fetchall()
    window, chars = _bot_config()
    tail = _trim(rows, window, chars)
    return rows[:len(rows) - len(tail)], tail


def render(rows: list, limit: int = 30000) -> str:
    """Текст для модели-сжимателя: tool-ответы обрезаны, при превышении limit
    остаётся самый свежий хвост."""
    out = []
    for r in rows:
        m = json.loads(r["content"])
        text = m.get("content") if isinstance(m.get("content"), str) else ""
        if m["role"] == "tool":
            text = text[:200]
        elif m.get("tool_calls"):
            text += " [вызовы: " + ", ".join(c["function"]["name"] for c in m["tool_calls"]) + "]"
        out.append(f"{m['role']}: {text}")
    return "\n".join(out)[-limit:]


def archive(conn, telegram_id: str) -> Path:
    """Полный сохранённый диалог до сжатия, без обрезки tool-ответов."""
    from health_core import db

    uid = str(telegram_id)
    if not uid.isascii() or not uid.isdigit():
        raise ValueError("Для архива нужен числовой Telegram ID")
    rows = conn.execute(
        "SELECT rowid, ts, role, content FROM chat_history WHERE telegram_user_id=? ORDER BY rowid",
        (uid,),
    ).fetchall()
    payload = {
        "telegram_user_id": uid,
        "messages": [{"rowid": r["rowid"], "timestamp": r["ts"],
                      "message": json.loads(r["content"])} for r in rows],
    }
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    directory = db.DB_PATH.parent / "history_archive" / uid
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / (hashlib.sha256(data).hexdigest() + ".json")
    if path.is_file() and path.read_bytes() == data:
        return path
    fd, temporary = tempfile.mkstemp(prefix=".history-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path


def replace(conn, telegram_id: str, up_to_rowid: int, summary: str) -> None:
    """Заменить все сообщения пользователя до up_to_rowid включительно одной
    сводкой. Она занимает освободившийся rowid, поэтому остаётся перед хвостом."""
    if not summary.strip() or _FOREIGN_IDENTITY.search(summary):
        raise ValueError("Сводка пуста или содержит постороннюю роль; исходные сообщения сохранены")
    archive(conn, telegram_id)
    with conn:
        conn.execute("DELETE FROM chat_history WHERE telegram_user_id=? AND rowid<=?", (str(telegram_id), up_to_rowid))
        conn.execute(
            "INSERT INTO chat_history(rowid, telegram_user_id, ts, role, content) VALUES (?, ?, ?, 'user', ?)",
            (up_to_rowid, str(telegram_id), _now_iso(),
             json.dumps({"role": "user", "content": _SUMMARY_TAG + "\n" + summary}, ensure_ascii=False)),
        )


def clear(conn, telegram_id: str) -> None:
    archive(conn, telegram_id)
    conn.execute("DELETE FROM chat_history WHERE telegram_user_id=?", (str(telegram_id),))
    conn.commit()


if __name__ == "__main__":
    import os
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["HEALTH_DB"] = str(Path(tmp) / "health.db")
        import health_core.db as db
        db.DB_PATH = Path(os.environ["HEALTH_DB"])
        conn = db.connect()
        db.migrate(conn)  # chat_history создаётся миграцией

        # --- round-trip: tool_calls переживают append -> load ---
        append(conn, "1", {"role": "user", "content": "привет"})
        append(conn, "1", {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "log_food", "arguments": "{}"}}],
        })
        append(conn, "1", {"role": "tool", "tool_call_id": "c1", "content": "ok"})
        append(conn, "1", {"role": "assistant", "content": "готово"})
        hist = load(conn, "1")
        assert len(hist) == 4
        assert hist[1]["tool_calls"][0]["function"]["name"] == "log_food", "tool_calls не пережили round-trip"
        assert hist[2]["tool_call_id"] == "c1"
        print("OK: tool_calls переживают append -> load")

        # --- whitelist: reasoning/refusal отсекаются, thought_signature/extra_content остаются ---
        append(conn, "5", {"role": "user", "content": "q"})
        append(conn, "5", {
            "role": "assistant", "content": None, "reasoning": "думаю", "reasoning_content": "думаю",
            "refusal": None, "annotations": [], "thought_signature": "sig", "extra_content": {"google": 1},
            "tool_calls": [{"id": "c9", "type": "function", "thought_signature": "tcsig",
                            "function": {"name": "noop", "arguments": "{}"}}],
        })
        h5 = load(conn, "5")[1]
        assert not ({"reasoning", "reasoning_content", "refusal", "annotations"} & set(h5)), h5
        assert h5["thought_signature"] == "sig" and h5["extra_content"] == {"google": 1}, h5
        assert h5["tool_calls"][0]["thought_signature"] == "tcsig", h5
        print("OK: whitelist истории: reasoning отсечён, thought_signature сохранён")
        clear(conn, "5")

        # --- clear чистит только своего пользователя ---
        append(conn, "2", {"role": "user", "content": "чужое сообщение"})
        clear(conn, "1")
        assert load(conn, "1") == [], "clear не должен оставлять сообщения своего пользователя"
        assert len(load(conn, "2")) == 1, "clear задел чужого пользователя"
        print("OK: clear чистит только своего пользователя")

        # --- обрезка по количеству: не больше history_window, и не оставляет tool в голове ---
        clear(conn, "3")
        for i in range(30):
            append(conn, "3", {"role": "user", "content": f"вопрос {i}"})
            append(conn, "3", {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": f"c{i}", "type": "function",
                                 "function": {"name": "noop", "arguments": "{}"}}],
            })
            append(conn, "3", {"role": "tool", "tool_call_id": f"c{i}", "content": "ok"})
        hist3 = load(conn, "3")
        window = _bot_config()[0]  # на сервере окно правят в config.yaml, не зашиваем 20
        assert len(hist3) <= window, f"окно не должно превышать history_window={window}, получили {len(hist3)}"
        assert hist3[0]["role"] == "user", (
            f"обрезка не должна оставлять '{hist3[0]['role']}' в голове списка"
        )
        print(f"OK: обрезка по count держит окно ({len(hist3)} сообщений), голова — 'user'")

        # --- обрезка по символам: длинные сообщения давят лимит раньше, чем count ---
        clear(conn, "4")
        big = "x" * 3000
        for i in range(10):
            append(conn, "4", {"role": "user", "content": f"{big}-{i}"})
            append(conn, "4", {"role": "assistant", "content": "ответ"})
        hist4 = load(conn, "4")
        total_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in hist4)
        assert len(hist4) < 20, "лимит символов должен был обрезать раньше, чем 20 сообщений"
        assert hist4[0]["role"] == "user"
        print(f"OK: обрезка по chars ({len(hist4)} сообщений, ~{total_chars} симв.), голова — 'user'")

        # --- split/replace: старое уходит в одну сводку, хвост цел и идёт после неё ---
        clear(conn, "6")
        for i in range(window):  # 2*window сообщений: часть гарантированно вне окна
            append(conn, "6", {"role": "user", "content": f"q{i}"})
            append(conn, "6", {"role": "assistant", "content": f"a{i}"})
        append(conn, "7", {"role": "user", "content": "чужое"})
        old, tail = split(conn, "6")
        assert old and tail and old[-1]["rowid"] < tail[0]["rowid"]
        replace(conn, "6", old[-1]["rowid"], "итог")
        h6 = load(conn, "6")
        assert h6[0]["content"].startswith("[Сводка") and h6[-1]["content"] == f"a{window - 1}", h6
        assert len(h6) == len(tail) + 1 and len(load(conn, "7")) == 1
        for i in range(window):  # сводка вышла из окна - load всё равно её отдаёт
            append(conn, "6", {"role": "user", "content": f"n{i}"})
            append(conn, "6", {"role": "assistant", "content": f"m{i}"})
        assert load(conn, "6")[0]["content"].startswith("[Сводка"), "сводка потерялась после выхода из окна"
        print("OK: split/replace: сводка вместо старого, хвост цел, чужой пользователь не задет")

        # --- умолчания при отсутствии bot: в config.yaml (не падаем) ---
        window, chars = _bot_config()
        assert isinstance(window, int) and isinstance(chars, int)
        print(f"OK: _bot_config() не падает без секции bot: -> window={window}, chars={chars}")

        conn.close()  # на Windows temp dir не удалится, пока файл БД открыт

    print("ALL OK: bot/history.py")
