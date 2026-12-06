"""Private Telegram guide for forwarding calls from the recipient's mobile SIM."""

import re
from pathlib import Path
from typing import Any

GUIDE = "Настроить переадресацию"
MODES = {
    "Если не отвечаю": (
        "61",
        "Телефон сначала звонит у вас. Секретарь ответит, если вы не снимете трубку.",
    ),
    "Если занято": ("67", "Секретарь ответит, когда сеть считает вашу линию занятой."),
    "Если вне сети": ("62", "Секретарь ответит, когда телефон выключен или вне зоны сети."),
    "Все звонки": ("21", "Все входящие сразу пойдут секретарю. Ваш мобильный звонить не будет."),
}
TEST = "Проверить звонком"
VODAFONE = "Vodafone Italia"
OTHER = "Другой оператор"
ACTIONS = {GUIDE, TEST, VODAFONE, OTHER, *MODES}


def menu(*labels: str) -> dict[str, Any]:
    return {"keyboard": [[{"text": label}] for label in labels], "resize_keyboard": True}


def instructions(action: str, directory: Path) -> tuple[str, dict[str, Any]]:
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
    try:
        line = (directory / "sip-forward-to").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        line = ""
    if not re.fullmatch(r"\+39[0-9]{6,12}", line):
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
        "Откройте клавиатуру приложения «Телефон». Для каждой команды нажимайте вызов "
        "с нужной SIM и дождитесь ответа сети. Стоимость зависит от тарифа.\n\n"
        f"1. Посмотрите текущую настройку и сохраните прежний номер, если он указан:\n*#{code}#\n\n"
        f"2. Включите переадресацию на секретаря:\n*{code}*{line}#\n\n"
        f"3. Проверьте, что сеть показывает номер {line}:\n*#{code}#\n\n"
        f"Отключить этот режим: ##{code}#\nЧтобы вернуть прежнюю переадресацию, "
        "повторите команду включения с прежним номером.",
        menu(TEST, GUIDE),
    )
