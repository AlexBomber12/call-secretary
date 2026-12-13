"""Private Telegram guide for forwarding calls from the recipient's mobile SIM."""

import hashlib
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

GUIDE = "Настроить переадресацию"
MODES = {
    "Если не отвечаю": (
        "61",
        "Телефон сначала звонит у вас. Секретарь ответит, если вы не снимете трубку.",
    ),
    "Если занято": (
        "67",
        "Чтобы второй звонок во время разговора перешёл секретарю, отключите ожидание "
        "вызова на этой SIM командой #43#. Телефон перестанет предлагать вторую линию. "
        "Позже вернуть ожидание вызова можно командой *43#.",
    ),
    "Если вне сети": ("62", "Секретарь ответит, когда телефон выключен или вне зоны сети."),
    "Все звонки": ("21", "Все входящие сразу пойдут секретарю. Ваш мобильный звонить не будет."),
}
TEST = "Проверить звонком"
VODAFONE = "Vodafone Italia"
OTHER = "Другой оператор"
MANUAL = {
    f"{verb} · {mode}": (mode, state)
    for mode in MODES
    for verb, state in [("Я включила", "manual_on"), ("Я отключила", "manual_off")]
}
ACTIONS = {GUIDE, TEST, VODAFONE, OTHER, *MODES, *MANUAL}


def menu(*labels: str) -> dict[str, Any]:
    return {"keyboard": [[{"text": label}] for label in labels], "resize_keyboard": True}


def destination(directory: Path) -> str:
    try:
        line = (directory / "sip-forward-to").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""
    return line if re.fullmatch(r"\+39[0-9]{6,12}", line) else ""


def instructions(action: str, line: str, receipt: str) -> tuple[str, dict[str, Any]]:
    if action == GUIDE:
        return (
            "Какой оператор у мобильной SIM, звонки с которой вы хотите передавать секретарю?",
            menu(VODAFONE, OTHER),
        )
    if action == VODAFONE:
        return (
            "Когда секретарю брать трубку? Чтобы сначала звонок поступал вам, "
            "выберите «Если не отвечаю».",
            menu(*MODES),
        )
    if action == TEST:
        return (
            "Позвоните на свой мобильный с другого телефона. Для режима «Если не отвечаю» "
            "дайте телефону звонить до ответа секретаря. Для других режимов создайте выбранное "
            "условие. Оставьте короткое сообщение и завершите звонок. Получатель увидит "
            "резюме в Telegram.",
            menu(GUIDE),
        )
    if not line:
        return (
            "Попросите владельца проверить номер линии секретаря. Затем откройте настройку снова.",
            menu(GUIDE),
        )
    if action == OTHER:
        return (
            f"Номер секретаря: {line}\nУточните у своего мобильного оператора команды "
            "включения, проверки и отключения для нужного условия и стоимость звонка.",
            menu(TEST, GUIDE),
        )
    code, effect = MODES[action]
    return (
        f"{action} · Vodafone Italia\n{effect}\n\n"
        f"Проверить  *#{code}#\nВключить  *{code}*{line}#\nОтключить  ##{code}#\n\n"
        "Сначала проверьте и сохраните прежний номер. Стоимость зависит от тарифа.",
        menu(
            f"Я включила · {action} №{receipt}",
            f"Я отключила · {action} №{receipt}",
            TEST,
            VODAFONE,
        ),
    )


def copy_buttons(mode: str, line: str) -> dict[str, Any]:
    code = MODES[mode][0]
    commands = [
        ("Проверить", f"*#{code}#"),
        ("Включить", f"*{code}*{line}#"),
        ("Отключить", f"##{code}#"),
    ]
    if code == "67":
        commands.extend([("Отключить ожидание", "#43#"), ("Вернуть ожидание", "*43#")])
    return {
        "inline_keyboard": [
            [{"text": f"📋 {title}", "copy_text": {"text": command}}] for title, command in commands
        ]
    }


STATUS = {"manual_on": "✅ Включено", "manual_off": "⚪ Отключено"}


def dashboard(
    db: sqlite3.Connection, scope: tuple[str, ...], change: tuple[str, str] | None = None
) -> str:
    key = "forwarding:" + hashlib.sha256("\0".join(scope).encode()).hexdigest()
    if change:
        mode, state = change
        stamp = datetime.now(ZoneInfo("Europe/Rome")).strftime("%d.%m.%Y %H:%M")
        db.execute(
            "INSERT OR REPLACE INTO metadata VALUES(?,?)",
            (key + MODES[mode][0], f"{STATUS[state]} · {stamp}"),
        )
    rows = ["Ваши отметки · время Италии"]
    for label, (code, _) in MODES.items():
        row = db.execute("SELECT value FROM metadata WHERE key=?", (key + code,)).fetchone()
        rows.append(f"{label} — {row[0] if row else '▫️ Нет отметки'}")
    return "\n".join(rows)
