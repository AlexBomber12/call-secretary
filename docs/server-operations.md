# Telephone runtime and SERVER operations

Актуальный путь для выделенной линии на SERVER описан в [руководстве SIP-секретаря](sip-service.md). Далее также описан отдельный вариант с USB-модемом.

H1 passed on SERVER for the dedicated SIM7600E-H with QMI and USB PCM. For the USB-modem deployment, live Realtime, private Telegram delivery, H2 and installation under the service account are pending. [Hardware acceptance](hardware-acceptance.md)

## The seven formerly missing scenarios

| Scenario | Implemented now | Still requires the actual machine/modem |
|---|---|---|
| US-O10 | Immutable release staging, systemd phone/worker units, private directories, explicit activation, consistent backup and release rollback | Target package install, USB permissions, reboot/update/rollback acceptance |
| US-O11 | Content-free modem/audio/voice/Telegram observations with timestamps, stale detection and queues grouped by state in `status` | Observe real device/network failures; idle is not an API connectivity probe |
| US-O12 | Spawned, independently killable capture/playback workers; bounded IPC; timeout/cancellation kills and reaps hung native work; systemd kills the entire cgroup on stop | Native PortAudio/device stress and reconnect checks. The real OS-process kill path is tested without audio hardware |
| US-H09 | SIM7600 Serial PCM at 8 kHz, or explicit PortAudio devices, with streaming conversion to/from Realtime 24 kHz and interruptible output | Measure live Realtime latency, sound quality and interruption on the accepted USB PCM path |
| US-H10 | `phone-run`: SIM7600 opener, call polling/ownership, Realtime/controller, private history and durable summary/outbox workers | A forwarded call on the actual Vodafone SIM; shared-line original-called metadata remains unproven |
| US-H11 | Fixed Italian local prompt via espeak-ng, prepared in memory before modem use. The bench confirmed the audible prompt and disconnection | Verify fallback and disconnection with the installed configuration |
| US-H12 | Remote hangup/replacement watcher, cancellation, ownership recheck before hangup, partial-text persistence, retained unknown budget, modem reopen with backoff and SIGTERM cleanup | USB loss/return, caller hangup, network outage and process restart on real equipment |

## Configuration gate

Until H1 is recorded, keep `PHONE_H1_CONFIRMED=false`. `phone-run` refuses before opening hardware or generating speech. The flag is an operator declaration, not an automatic hardware test or proof of H1. It never starts the service on its own.

After Serial PCM passes H1, set the verified paths in the private environment file.

```dotenv
STATE_DIR=/var/lib/call-secretary
PHONE_H1_CONFIRMED=true
PHONE_INGRESS_ID=dedicated-family-modem
MODEM_CONTROL_DEVICE=/dev/serial/by-id/REPLACE_WITH_ACCEPTED_INTERFACE
MODEM_PCM_DEVICE=/dev/serial/by-path/REPLACE_WITH_VERIFIED_PCM_PATH
MODEM_AUDIO_RATE=8000
```

### QMI voice control on the accepted modem

For the accepted SIM7600E-H, set `MODEM_VOICE_TRANSPORT=qmi` explicitly in the private configuration alongside the accepted AT and PCM paths. The software default is `at`. QMI mode uses system Python with the Ubuntu packages `python3-gi` and `gir1.2-qmi-1.0`. The main process retains its pinned dependencies.

The QMI character device must be readable and writable by the call-secretary account. Match only interface 05 of the same physical SIM7600, using the verified USB identity and the uninstalled udev template. Set ID_MM_DEVICE_IGNORE=1 on the dedicated modem's USB device. Call Secretary discovers the matching QMI device from the verified AT and PCM ports. A dynamically reassigned cdc-wdm number cannot select the SMS modem.

QMI supplies call state and ends the owned call by ID. H1 confirmed that the waiting caller kept ringing after release and that PCM shut down once the line returned to idle. AT on this path provides PCM setup and cleanup. Check permissions under the service account before activation. The H1 bench ran with elevated device access. [Hardware acceptance](hardware-acceptance.md)

Serial PCM uses mono signed PCM16 at 8 kHz over the dedicated SIM7600. The AT and PCM paths must identify interfaces on the same physical modem. The application checks the model and opens the interfaces exclusively. In a legacy PortAudio configuration, leave `MODEM_PCM_DEVICE` empty and use the exact device name in `MODEM_AUDIO_DEVICE`, optionally overridden by `MODEM_AUDIO_INPUT` and `MODEM_AUDIO_OUTPUT`. Record the accepted mono PCM16 rate in H1.

After the modem confirms the owned call is active, the Serial PCM driver checks the 8 kHz mode and starts PCM registration. Afterward it disables PCM only on an idle modem. Leave shared-line automatic routes absent until H2 verifies original called numbers. The assistant asks who the call is for when ingress is ambiguous.

Phone service requires an enabled/enrolled recipient and a configured Telegram bot. Missing/stale voice configuration or exhausted budget uses the local prompt without a paid request. At most one call is accepted. Voice capture starts only after the Realtime session acknowledgement; no call audio is saved.

## SIP recovery and month boundaries

On startup the SIP agent holds the runtime lock while it queues interrupted SIP calls for
reports. It leaves other ingress channels alone. If pricing validation fails after the
gateway has answered, the local prompt plays and a voice-unavailable report is queued.

A call near midnight can reserve capacity in two months. Confirmed charges count once
in the configured local month of each usage event. A summary checkpoint preserves the
request time across restarts. Uncertain costs retain their reservations until review.
For a verified per-call total, `budget-reconcile` apportions the amount by recorded
usage in each month, assigning the total to the earliest reservation if no positive
usage is recorded. This is an estimate of the monthly split. To correct previously
duplicated amounts, reconcile each affected call against its verified total. Existing
closed calls are not automatically rewritten.

A timeout while connecting to the provider or waiting for the initial session
acknowledgement triggers the local service message. Only expiry of the overall call
deadline is reported as a duration limit. The `blocked_summaries` section of `review`
lists call IDs and local times for jobs blocked before delivery, including a removed
recipient profile. Check the original profile before any manual recovery.

## Model selection and billing review

`REALTIME_MODEL` accepts `gpt-realtime-2.1` and `gpt-realtime-2.1-mini`. The defaults for `TRANSCRIPTION_MODEL` and `SUMMARY_MODEL` are `gpt-transcribe` and `gpt-6-luna`. Existing configurations may select `gpt-4o-mini-transcribe` through 2027-02-25 and `gpt-4.1-mini` through 2027-01-13. Application validation rejects the retired values on their published shutdown dates. [Model shutdowns](https://developers.openai.com/api/docs/deprecations)

Set `BILLING_REVIEWED_ON` in the private environment after checking the provider's tariffs. `call-secretary status` prints the UTC review date and last valid date. `expires_soon` starts five days before the last valid date. Expired approval stops new paid voice and summary requests. A saved summary can still be delivered, with its original EUR charge recovered from the stored tariff. Older checkpoints without a tariff retain any unrecorded costs for reconciliation.

The application reserves a conservative EUR allowance and keeps a separate transcription estimate. The global standard tariff for GPT-Transcribe on November 23, 2026 was $0.0045 per minute. GPT-6 Luna text cost $0.10 per million input tokens and $0.50 per million output tokens. Set `SUMMARY_MODEL=gpt-6.1-terra` to use GPT-6.1 Terra in the pilot. Its global standard rates on November 29, 2026 were $1 and $5 per million input and output tokens. Both models use structured output with prompt caching disabled for summaries. Verify account access and measured costs in the pilot. [OpenAI pricing](https://developers.openai.com/api/docs/pricing) · [GPT-Transcribe](https://developers.openai.com/api/docs/models/gpt-transcribe) · [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra)

## Audio isolation and local prompt

Each native direction runs in a spawned process, not the service thread pool. IPC carries at most one small request per lane. Normal operations time out after 2 seconds, opening after 8 seconds. Failure/cancellation terminates the lane, escalates to kill and reaps it. A process that cannot be reaped is fatal so the service supervisor restarts the cgroup. Full cleanup is attempted for both directions. The microphone prototype also uses these workers.

Fatal cleanup has a distinct error type, preserved through initial/replacement opening, cancellation, concurrent caller/USB events and serial cleanup. The call/error job is finalized before it escapes. CLI then uses a hard failure exit so Python's multiprocessing shutdown cannot wait indefinitely for that daemon; the systemd unit stops the entire cgroup. Run production through the provided supervisor, including during fault tests. A normal provider failure instead closes old audio and opens fresh workers for the local phrase.

The converter uses Python 3.12 `audioop.ratecv` state across frames and resets output state on interruption. Python is pinned below 3.13 because audioop is removed there. This is a transport implementation, not a claim of measured acoustic quality. [Python audioop documentation](https://docs.python.org/3.12/library/audioop.html), [sounddevice raw-stream API](https://python-sounddevice.readthedocs.io/en/0.5.3/api/raw-streams.html), [multiprocessing lifecycle](https://docs.python.org/3.12/library/multiprocessing.html).

`espeak-ng --stdout -v it` renders only a fixed phrase: “Mi dispiace, al momento non posso prendere un messaggio. Riprovi più tardi.” Its WAV/PCM stays in memory, is validated/bounded and is prepared before opening the modem. No conversation text is passed to a local speech executable. Core dumps are disabled in the units; audio workers do not receive credentials as arguments. They use byte packets, not unpickled external events.

The ten-minute timer includes audio opening, answering, API connection and dialogue. The caller/replacement watcher remains active during the local phrase. Cleanup and hangup add bounded control and worker latency. Measure the actual network-side cutoff during live Realtime acceptance. After a crash or power loss, the restarted service refuses an already active unowned call until it ends. Summary recovery retains its partial text and unknown bill.

## Reports and Telegram delivery

The report contains the caller's request, material clarifications and expected action in Russian. It uses continuous prose and identifies both the network caller ID and any callback contact provided by the caller. Silence, incomplete recognition, and an unavailable summary have distinct Russian messages. After a summary failure, the recognized words remain in the local database.

Reports keep their chat and call ID across retries. The worker retries transient Telegram startup failures and respects the delay in a 429 response. An active webhook or permanent authentication failure stops the worker and leaves the queue intact. A lost success response can produce a duplicate with the same call ID. [Telegram Bot API](https://core.telegram.org/bots/api)

Set `ADMIN_TELEGRAM_CHAT_ID` to the operator's positive private chat ID to enable alerts for unresolved or disputed recipients. The bot checks the chat before sending. Alerts show the local call time and routing status. Use the local review command for the internal ID. The conversation stays in private application state.

## Stage installation, without activating phone service

The scripts are for Ubuntu with systemd, **not for execution on the current Windows development host**. Use a reviewed public source checkout/sdist containing `deploy/`. Nothing reads private vault material or the SMS gateway configuration.

On the target, install Python 3.12/venv, libportaudio2, espeak-ng and psmisc using the target's package manager. Then run the reviewed script as root:

```sh
bash deploy/install-server.sh /path/to/public-source RELEASE_ID
```

It stages `/opt/call-secretary/releases/RELEASE_ID`, installs the pinned dependencies and package, creates a dedicated service account/private directories and installs only this application's two systemd units. It does not start or enable either unit, install udev rules or change existing modem services. It does not copy source `.env`, family YAML, recordings, state or arbitrary files. Release IDs cannot include paths and existing releases are not overwritten. Review source before running any installer as root.

Create `/etc/call-secretary/family.yaml` and `/etc/call-secretary/secretary.env` from public examples, owned by root:call-secretary with mode 0640; directory mode 0750. Explicitly use `STATE_DIR=/var/lib/call-secretary`. Keep real credentials and family data out of release directories. Use the staged release executable as the service user for invitations; see [Telegram setup](telegram-setup.md). Fill all `.env` key fields explicitly, even blank, to avoid inheriting a different global project key.

The udev file is an **uninstalled template**. During H1, verify a unique parent USB serial across every relevant interface before substituting it. Match only the dedicated modem, grant its tty/sound nodes to the service group, and set ModemManager ignore only for that device. Reload rules and replug only that modem. Do not disable ModemManager globally or change/reset the existing SMS device. If the serial is absent/nonunique, design and verify a different narrow match before installing a rule.

## Activation, upgrade and rollback

After private configuration and enrollment, activate only the worker if desired:

```sh
bash deploy/activate-release.sh RELEASE_ID
```

After H1, explicitly include the phone service:

```sh
bash deploy/activate-release.sh RELEASE_ID --phone
```

Activation checks the candidate from the service working directory, using the private environment file and the effective state path. It validates Telegram settings, enrollment conflicts, and the H1 configuration when `--phone` is selected. These checks happen before any unit is stopped. The script then backs up the SQLite database, switches `current` atomically, and checks the requested units started. A detected failure restores the previous link and the units' previous startup state. Runtime health and hardware still require live acceptance.

For a planned rollback, use a previously staged release that supports the same preflight options and the desired `--phone` mode. Automatic rollback restores the previous release directly. Retain previous releases and backups. This release keeps SQLite schema version 1; future incompatible migrations need a separately reviewed restore procedure. Do not restore a backup over a running service. A restore can repeat notifications/lose post-backup updates; review fixed destinations and usage before resuming. Unknown costs require billing reconciliation, not automatic zeroing.

```sh
systemctl status call-secretary-phone call-secretary-worker
journalctl -u call-secretary-phone -u call-secretary-worker --since today
sudo -u call-secretary /opt/call-secretary/current/venv/bin/call-secretary \
  --profiles /etc/call-secretary/family.yaml --env-file /etc/call-secretary/secretary.env status
```

`health` is a last-observed snapshot, not a live probe: unknown means never observed, stale means older than 30 seconds or a clock jump, idle means no active operation, ready/active describe a recent operation, unavailable records a failure. Telegram success/failure refreshes its observation. Queue counts distinguish waiting_destination/blocked/leased/pending/complete; blocked items are not silently reassigned. No tokens, device paths, names or transcript content appear in these health entries.

When a live phone call switches to the local fallback, the journal records the stage and a short diagnostic category. Provider messages, call contents and recipient details stay out of the journal.

The units use a dedicated account, 0700 state, 0077 umask, no core dumps, restricted writable paths, restart limits and `KillMode=control-group`. [systemd service lifecycle documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html). Service restart does not reset USB or modify other services. Run reboot, update/rollback, permissions and failure acceptance on SERVER only after the modem arrives.

Для подготовки контейнерного SIP-входа выполните [проверку сети SIP-контейнера](sip-container-network.md).

### Проверка качества разговора

Для разбора звонка используйте на SERVER локальный текст обеих сторон из
`Store.transcript(call_id)`. Реплики упорядочены по времени и помечены ролью.
Метка `interrupted` означает, что воспроизведение прервалось. Человек мог услышать
только начало сгенерированной фразы. Текст хранится без автоматического удаления.

При жалобе на повторные вопросы проверьте, как распознался первый вопрос и ответил
ли на него секретарь в следующей реплике. При изменении инструкции перенесите в
тест вымышленный пример такой ситуации. На контрольном звонке проверьте ответ на
слух. Содержание реального разговора остаётся на SERVER.

### SIP-пилот

Запуск выполняет `deploy/start-sip.sh` после проверки сети и приватной конфигурации.
Для выделенной линии используется один голосовой канал. Второй вызов получает сигнал
занятости. Если платный сеанс недоступен, шлюз передаёт местную итальянскую фразу.
Для разбора выполните `docker exec call-secretary-sip-reports-1 call-secretary --profiles /config/family.yaml --env-file /config/secretary.env review`.
Команда показывает внутренние ID, местное время, спорные и неназначенные звонки,
задержанные доставки и незакрытые резервы. Сумму сверяют с биллингом перед budget-reconcile.
Работающий обработчик уведомляет оператора или владельца о приближении срока проверки тарифов.

Для проверки NAT позвоните ближе к концу интервала регистрации после простоя.
Проверьте входящий вызов и двустороннюю речь. Обновление регистрации запускает интервал заново.
