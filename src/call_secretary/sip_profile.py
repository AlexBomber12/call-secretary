"""Prepare the dedicated SIP overlay without changing the source family or enrollment."""

from typing import Any

from call_secretary.config import ConfigError, chat_id


def configure_recipient(
    data: dict[str, Any], name: str, owner: str, binding: tuple[str, int] | None
) -> None:
    rows = {p["id"]: p for p in data["profiles"]}
    routes = data.setdefault("ingress_routes", [])
    if "sip_recipient" in rows or any(r["ingress_id"] == "vodafone-sip" for r in routes):
        raise ConfigError("Dedicated SIP configuration already exists in the source family")
    explicit = next(
        (
            pid
            for pid, row in rows.items()
            if chat_id(row.get("telegram_chat_id"), "Recipient") == owner
        ),
        None,
    )
    pid = explicit or "sip_recipient"
    if binding is not None:
        pid, active = binding
        if not active or (explicit is not None and explicit != pid):
            raise ConfigError("Owner enrollment is disabled or conflicts with the configured chat")
    if pid in rows:
        profile = rows[pid]
        if not profile.get("enabled", True) or chat_id(
            profile.get("telegram_chat_id"), "Recipient"
        ) not in (None, owner):
            raise ConfigError("Owner profile is disabled or configured for a different chat")
    elif pid == "sip_recipient":
        profile = {"id": pid}
        data["profiles"].append(profile)
    else:
        raise ConfigError("Owner enrollment references a profile absent from the source family")
    profile.update(
        owner_name=name,
        recipient_aliases=[name],
        greeting=f"Pronto, sono l’assistente di {name}. Che messaggio posso lasciarle?",
        instructions=(
            f"Chiedi chi chiama e cosa desidera comunicare a {name}. " + "Non assumere impegni."
        ),
        report_language="ru",
        enabled=True,
        telegram_chat_id=owner,
    )
    routes.append({"ingress_id": "vodafone-sip", "profile_id": pid, "validated": True})
