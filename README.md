# Call Secretary

Голосовой секретарь для звонков, переадресованных на домашнюю линию. Он отвечает «Pronto», принимает сообщение на языке звонящего и отправляет получателю личное резюме на русском в Telegram. Имена сохраняются на исходном языке. В рабочей конфигурации одна SIP-линия закреплена за одним получателем.

## Как начать

1. Владелец открывает личный чат бота, вводит `/start`, нажимает **Выбрать получателя** и выбирает нужный аккаунт Telegram.
2. Получатель открывает бота по имени и нажимает **Начать → Получать отчёты**. Отчёты о звонках, начавшихся до подтверждения, получает владелец, о последующих — только получатель.
3. В меню **Настроить переадресацию → Vodafone Italia** получатель выбирает условие. Бот показывает готовую команду с номером линии. Её нужно набрать в приложении «Телефон» на мобильной SIM.
4. Для проверки режима **Если не отвечаю** позвоните с другого телефона на мобильный. Дождитесь ответа секретаря, оставьте сообщение и проверьте личный чат.

[Все режимы, команды и проверка результата](docs/sip-service.md) · [Привязка Telegram и доставка](docs/telegram-setup.md)

## Как проходит звонок

Мобильный оператор направляет звонок на домашний номер. В Docker на SERVER шлюз Asterisk принимает его по SIP через выделенный маршрут Vodafone DSL. Агент получает звук через AudioSocket и ведёт разговор с помощью OpenAI Realtime. После завершения отдельный обработчик готовит резюме и доставляет его через Telegram. Текст разговора и очередь доставки хранятся локально в SQLite. Приложение не сохраняет аудиозаписи.

Проверены регистрация SIP, входящий разговор в обе стороны и доставка отчёта владельцу. Для нового получателя проверка завершается реальным переадресованным звонком и получением резюме. В пределах выделенной линии доступен один одновременный разговор, с ограничением в десять минут. Затраты на платные сеансы учитываются в общем бюджете.

## Разработка и другие варианты телефонии

После [установки для разработки](docs/development.md) можно пройти сценарий на вымышленных данных без платных API и отправки сообщений:

```sh
call-secretary --profiles config/family.example.yaml simulate --recipient member_b --show-report
```

В репозитории также есть отдельная реализация телефонии через SIM7600E-H. Для неё пройдена аппаратная проверка H1 с QMI и USB PCM. Статус H2 и порядок испытаний описаны в [программе проверки модема](docs/hardware-acceptance.md). Работающая SIP-конфигурация использует Asterisk.

## Справочник

- [Contributor workflow, CI and review rules](AGENTS.md)
- [Development and offline checks](docs/development.md)
- [Implementation status](docs/progress.md)
- [Full code review, fixes and validation (Russian)](docs/review-2026-11-08.md)
- [User scenarios, verification matrix and remaining acceptance (Russian)](docs/user-scenarios.md)
- [Telephone runtime, hardware gate, SERVER installation and rollback](docs/server-operations.md)
- [Operator next steps (Russian)](docs/operator-next-steps.md)
- [Voice prototype](docs/voice-prototype.md)
- [SIM7600 call control](docs/sim7600-control.md)
- [Telegram enrollment and delivery](docs/telegram-setup.md)
- [Goal and specification (Russian)](docs/spec.md)
- [Implementation plan (Russian)](docs/plan.md)
- [Planned PR scope and acceptance criteria (Russian)](docs/pr-breakdown.md)
- [Architecture and hardware acceptance](docs/architecture.md)
- [Family routing and private reports (Russian)](docs/family-routing.md)
- [Synthetic family configuration](config/family.example.yaml)
- [Configuration template](.env.example) — copy to a private `.env`; never commit credentials.

Production credentials, phone numbers, transcripts and host configuration stay outside this public repository. Public visibility does not select an open-source license; licensing is still to be decided.
