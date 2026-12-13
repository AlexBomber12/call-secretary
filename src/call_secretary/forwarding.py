"""Private Telegram guide for forwarding calls from the recipient's mobile SIM."""

import hashlib
import re
import sqlite3
import subprocess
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
    for verb, state in [("Включено", "manual_on"), ("Отключено", "manual_off")]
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


def instructions(action: str, line: str) -> tuple[str, dict[str, Any]]:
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
        menu(f"Включено · {action}", f"Отключено · {action}", TEST, VODAFONE),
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


STATUS = {
    "on": "✅ На секретаря",
    "other": "↗️ Другой номер",
    "off": "❌ Отключено",
    "manual_on": "☑️ Включено вручную",
    "manual_off": "☐ Отключено вручную",
}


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
    rows = ["Последние отметки · время Италии"]
    for label, (code, _) in MODES.items():
        row = db.execute("SELECT value FROM metadata WHERE key=?", (key + code,)).fetchone()
        rows.append(f"{label} — {row[0] if row else '▫️ Ещё не проверено'}")
    return "\n".join(rows)


CONDITIONS = {
    "61": (
        r"unanswered|no reply|no answer|без ответа|отсутствии ответа|"
        r"нет ответа|при неответе|не отвеча\w*|mancata risposta|non rispond\w*|senza risposta"
    ),
    "67": r"busy|занят\w*|occupat\w*",
    "62": r"unreachable|not reachable|недоступ\w*|вне зоны|non raggiungibile|irraggiungibile",
    "21": (
        r"unconditional\w*|always|all calls|все вызовы|"
        r"безуслов\w*|всегда|incondizionat\w*|sempre"
    ),
}


def recognize(text: str, mode: str, line: str) -> str | None:
    text = " ".join(text.lower().split())
    voice = re.split(r"\b(?:data|fax|sms|данн\w*|факс\w*|dati)\b", text, maxsplit=1)[0]
    if (
        not re.search(r"forwarding|переадресац\w*|inoltro|trasferimento|deviazione", voice)
        or not re.search(r"\b(?:voice|голос\w*|voce|vocali)\b", voice)
        or re.search(r"failed|error|ошиб|не удалось|не выполн|non riusc|fallit", voice)
    ):
        return None
    detected = [c for c, pattern in CONDITIONS.items() if re.search(pattern, voice)]
    if detected != [MODES[mode][0]]:
        return None
    disabled = re.search(r"\b(disabled|отключ\w*|выключ\w*|disattivat\w*|disabilitat\w*)\b", voice)
    enabled = re.search(r"\b(enabled|включ\w*|активна|attiv(?:at)?[oa]|abilitat[oa])\b", voice)
    numbers = re.findall(r"\+?\d(?:[ ().-]*\d){5,}", voice)
    if disabled and not enabled and not numbers:
        return "off"
    if (
        disabled
        or not enabled
        or len(numbers) != 1
        or re.search(r"\b(not enabled|не включ\w*|не активна|non attiv\w*|non abilitat\w*)", voice)
    ):
        return None
    digits = re.sub(r"\D", "", numbers[0])
    if digits in {line[1:], "00" + line[1:], line[3:]}:
        return "on"
    return "other"


def read_image(data: bytes) -> str:
    if not data.startswith(b"\xff\xd8\xff"):
        return ""
    try:
        result = subprocess.run(
            [
                "prlimit",
                "--as=536870912",
                "--cpu=10",
                "--",
                "tesseract",
                "stdin",
                "stdout",
                "-l",
                "rus+ita+eng",
                "--psm",
                "6",
            ],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=14,
            check=True,
            env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1"},
        )
        return result.stdout.decode("utf8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
