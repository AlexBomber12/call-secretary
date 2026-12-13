# Telegram setup

Use one dedicated family bot; it can deliver private reports to all enrolled profiles. Existing SMS gateway credentials and bot settings are not read or modified.

## Enrollment through the private bot

For a dedicated SIP line whose reports go to the owner, open the bot in a private chat,
send `/start`, tap **Выбрать получателя**, and select the recipient’s Telegram account.
Give the recipient the bot’s username. They open it, tap **Start**, then **Получать отчёты**.
The owner receives reports for calls that started before confirmation. Only the selected
recipient receives reports for calls that start afterwards. Opening the bot again shows
the current status. The owner can correct the selection until the recipient confirms.
After confirmation the owner can use `/start`, **Отключить получателя** and the one-time
confirmation button to revoke the recipient. This blocks outstanding reports pinned to
that recipient, including active calls. A send already in flight may still complete.
Reports for new calls go to the owner until another recipient accepts.

The owner and confirmed recipient can open **Настроить переадресацию**. Select the mobile
SIM operator and the forwarding condition. Tap **📋 Проверить** to copy the query, paste it into the phone keypad and call
from the forwarding SIM. Repeat with **📋 Включить** or **📋 Отключить** as needed.
Run the query again and send a fresh screenshot as a Telegram photo in the same private
chat within 15 minutes of choosing the mode. Reopen the mode after a worker restart.
The reports container runs Tesseract locally (Russian, Italian and English). A green check
requires a matching voice condition, enabled status and destination. The dashboard shows
the last observation per chat and destination with the time in Italy. Manual marks have
a separate label. A failed reading leaves the previous observation in place. The service
stores the status and time only. Telegram retains the photo in the conversation. For Vodafone Italia, the guide includes the current-setting query, activation,
per-condition cancellation and a test call. For other carriers it displays the destination.
The reports service reads the destination from the private ASCII file `sip-forward-to` in
its state directory. Provision only the dedicated line number in international format.
See [Vodafone's forwarding guide](https://www.vodafone.it/privati/area-supporto/servizi-aggiuntivi/servizi-voce-chiamate/come-funziona-trasferimento-chiamata.html).

Set `OWNER_TELEGRAM_CHAT_ID` in the private environment to the owner's existing, verified personal Telegram chat ID. Start the worker with the family profiles configured. The owner opens the bot and uses `/profiles` to see which profiles are connected. For a free profile, the owner sends `/invite <profile-id>` and forwards the resulting one-hour link privately to the intended recipient.

The recipient opens the link and presses Start. The bot gives them an approval command. The recipient sends the command to the owner in their existing personal Telegram chat. The owner checks who sent it and pastes the command into their private chat with the bot. Both chats receive confirmation. A bare Start, an expired link, a group command or opening the link alone cannot activate the profile.

Keep the owner setting empty to use the command-line enrollment flow below. When it is set, even a link generated with the command-line tool requires the owner's approval in Telegram. A restart without the owner setting cannot activate an outstanding approval link.

## Initial setup and command-line enrollment

1. In Telegram, open the official `@BotFather`, run `/newbot`, and choose a name/username. Save its token directly in private `.env` as `TELEGRAM_BOT_TOKEN`; do not paste the token into this chat, GitHub or a shell command.
2. Run `call-secretary worker --offline-summaries` for initial enrollment. This uses Telegram but makes no OpenAI requests. The worker refuses a bot with an existing webhook and never removes it. Only one worker per state directory can poll updates.
3. For each approved profile, run `call-secretary invite --profile <profile-id> --bot-username <bot-username>`. The printed link is a private credential valid for one hour. Give it only to its intended family member.
4. That person opens their link in a private Telegram chat and presses Start. The token is consumed once; only its hash was stored. One private chat cannot occupy two profiles. Names alone cannot claim a profile.
5. Enable intended profiles in private YAML. Before live voice, fill the OpenAI/rate settings described in the [voice prototype guide](voice-prototype.md). Run `call-secretary worker` to generate and deliver Russian summaries. If a summary is unavailable, the report says so in Russian and the recognized words stay in the local database.

Reports received before enrollment wait for the destination instead of being discarded. A recipient remains fixed in each queued report. `unbind --profile <id>` revokes the binding and blocks unsent old reports; reassignment does not redirect those reports to someone else's chat. Remove any explicit YAML chat ID before unbinding so a restart cannot silently restore it.

Revocation also covers assigned active calls and pending summaries that have not created an outbox entry yet. Durable per-call revocation markers prevent a late summary worker from making an old call deliverable after reassignment. New calls can use the new binding. If a private chat ID is supplied through YAML instead of an invitation, importing it releases matching waiting reports once the profile is enabled; Restarting synchronizes enablement for both invitation and YAML bindings and releases waiting reports for enabled, still-bound profiles. Revocation blocks remain blocked.

Transient send errors use persistent backoff and Telegram retry-after. A crash after a successful send but before local acknowledgement can cause a duplicate of the same visible report; the ID remains local. Blocked destinations retain their reports for operator review. `backup --destination <new-path>` creates a consistent SQLite copy; treat it as private, like the original state.

Removing a profile from YAML blocks its queued reports without stopping delivery for the remaining family. Previously issued invitations for a removed profile are rejected and revoked when presented; they cannot stop the polling worker.

Automated tests use a fake Telegram service. Real bot enrollment/delivery has not been performed yet.
