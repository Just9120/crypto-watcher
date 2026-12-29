# CryptoWatcher

CryptoWatcher — персональный Telegram-радар для Bybit Spot USDT и USDT Perpetual. По закрытым свечам пять детекторов оценивают рыночное движение. Алерт показывает пару, направление, причину сигнала и доступный фьючерсный контекст.

Радар сканирует рынок на 5m/15m, использует 1m/3m для приоритетных пар и 30m/1h для контекста. В watchlist до 10 токенов с ручным закреплением и автоотбором. Для приоритетного сигнала целевой срок от закрытия свечи до подтверждения Telegram составляет 60 секунд. Автоотбор по сигналу применяется к последующим решениям. В Telegram доступны управление уведомлениями, настройка порогов и дайджест по запросу или расписанию.

## Переход на рабочую базу персонального радара

Для новой установки укажите в `DATABASE_FILE` путь к новой SQLite. Для перехода со старой схемы остановите экземпляр бота и подготовьте отдельный файл в существующем каталоге. Команда удерживает блокировку писателя на время чтения, проверяет владельца и целостность подготовленной базы. Замените пути и числовой ID владельца своими значениями.

```bash
python -m cryptowatcher.radar_upgrade --source /data/legacy.sqlite3 --destination /data/radar.sqlite3 --owner-id 12345
```

После успешного перехода укажите подготовленный файл в `DATABASE_FILE`. В нём сохраняются настройки с их revision, закрепления и автоматический watchlist, заглушения, подписка на дайджест, активные движения, состояния детекторов и ожидающие доставки. Для недавней сводки переносятся карточки текущего и последнего полного интервала. Исходная БД остаётся на прежнем пути. Повторная команда с уже существующим назначением завершается до записи.

## Документация

- [Product scope и стабильные AC](docs/product_scope.md)
- [State ownership, JSON compatibility и SQLite migration](docs/state_contract.md)
- [Runtime boundaries](docs/architecture.md)
- [CI/CD, VPS target, первая поставка и recovery](docs/runbooks/delivery.md)
- [Рабочая база и проверка нагрузки](docs/runbooks/radar-storage.md)
- [Исторический tooling: конвертация qualified history backup](docs/runbooks/delivery.md#изолированная-конвертация-legacy-history-backup)
- [Исторический tooling: compact snapshot](docs/runbooks/delivery.md#read-only-измерение-compact-current-dataset)
- [Repository procedures](AGENTS.md) и [CI/CD configuration contract](ci-cd-rules.md)

Рабочее хранение ограничено данными текущих расчётов, сигналов, дайджеста и доставки. Настройки владельца и закрепления сохраняются между запусками. См. [требования к радару](docs/product_scope.md).

## Работа над проектом

Начни с [AGENTS.md](AGENTS.md), действующих [требований и AC](docs/product_scope.md)
и команд ниже. Установленный `project-workflow` задаёт процедуру работы.
Для проверок и поставки используй [CI/CD Rules](ci-cd-rules.md) и
[действующий runbook](docs/runbooks/delivery.md).

Рабочее состояние общих клонов и worktrees хранится по привязке `origin` в
`~/.codex/project-state/github.com/just9120/crypto-watcher/`. В `active/<goal-id>.md`
находятся план, Validation Plan и checkpoint текущей задачи. `backlog.md` хранит
согласованные открытые обязательства. `audits/` содержит отчёты и доказательства.
Эти данные локальны для машины. При передаче сверь привязку и доступ к нужной записи.

В чистом клоне без локального состояния восстанови доступные факты по этому README,
спецификации, коду, Git и первичным PR/CI/CD records. Для новой задачи этого достаточно.
Для незавершённой локальной работы потребуется её checkpoint и доступ к ветке либо
переданному артефакту. Перед изменениями проверь свежий `origin/main` и текущий scope.

## Stack и установка

Target runtime: Python 3.11/Linux; PTB20.8 с job queue, HTTPx async, websockets17.1 и стандартный SQLite. APSW3.53.4.0 используется для bounded full validation private snapshots; Zstandard0.25.0 — для pre-deploy archives и lossless shared-body decoding. Lockfiles с hashes генерируются uv для Python3.11; `requirements.in` / `requirements-dev.in` — inputs, соответствующие `.txt` — canonical installation locks. Нужны только Telegram Bot API и public Bybit endpoints; Redis/DB server не требуются. Tests используют disposable fixtures и mocked adapters, без API tokens и сети.

Isolated history converter дополнительно использует source-pinned yyjson0.12.0
helper, собранный отдельной стадией Docker с fixed GCC image digest. Radar runtime
его не выбирает. Linux dev/CI перед native tests выполняет из root:

```bash
python scripts/build_native.py
```

Команда требует GCC/C99 и проверяет upstream hashes; runtime image уже содержит
готовый helper и license. `history_rebuild --backend native` требует этот artifact,
`--backend python` выбирает прежний путь; default `auto` указывает фактический
backend в результате. Windows local checks используют Python fallback, required
Linux/image checks проверяют native artifact. Budget и data/recovery gates одинаковы.

Та же команда собирает frozen-image VFS с pinned SQLite3.53.4 headers и
Zstd1.5.7 decoder. Он выполняет прежний full `integrity_check`/CHECK через
SQLite extension API, физически запрещает запись source и сохраняет общий
deadline/CPU1/RAM4GiB. Mutable capture использует Python VFS; frozen source и
recovery выбирают native helper при наличии Linux artifact. Отсутствующий helper
оставляет portable Python path; повреждённый или несовместимый установленный
helper прекращает validation. Frozen-image extension отделён от runtime БД. Native
corruption/bounds/lifetime/deadline fixtures входят в required Linux suite.

Эта же сборка создаёт `numeric_frame.so` ABI3 для bounded BP1/BR1 flat layout
и read-only NF/NR/NS2 proof. Transpose только копирует байты без allocations или
float arithmetic. Python проверяет BF1/checksum/Zstd bounds и OW mask, native
flatten сохраняет прежние BR1/BP1 shape/identity/length checks, а native proof
читает до64 current parent/ref rows на frame, проверяет прежние NR/NS2 preimages через
OpenSSL из Python и NR2 header через pinned Zstd. Extension не пишет данные,
проверяет до8frames за вызов с временным blob не более1153737B и не сохраняет
connection/statement/cache; загрузка разрешена только на время
установки exact artifact. Прежний shared pure cache остаётся1MiB. При отсутствии
artifact работает portable path; повреждённый installed artifact прекращает
чтение. Linux CI и image checks требуют корректный artifact, byte-exact parity
и полный finite structural read в прежнем50s budget.

Сборка также создаёт `frozen_codec.so` для чистых операций над прежними
NR1/NR2, CJ3, SB2/JS1 и SB3: чтение leases, typed JSON и source values,
проверка новых source bytes и неизменности сохранённых revisions. Python minor
и размер указателя проверяются до загрузки Python objects; headers берутся из
того же pinned runtime image. Formats, SQL ownership/CAS/retention guards и
размеры caches сохраняются. Отсутствие helper или неподдержанный fast-path
вход оставляют полный portable путь; повреждённый installed artifact закрывает
операцию. Linux tests проверяют exact bytes/types/float bits, malformed inputs,
fresh mutable outputs и reference lifetime, а ASAN/UBSAN — фактические CPython
materialization paths. Эти проверки не заменяют whole-service throughput,
shared-VPS capacity и непрерывное наблюдение.

На Linux `packet_io.so` выполняет bounded incremental I/O арены через SQLite C API
на текущем соединении Store. Закрытие временного BLOB не оставляет записей
в списке weakrefs CPython. Границы опубликованных байтов, контрольные суммы,
транзакция и schema арены сохраняются. Сборка образа проверяет чтение и запись
через extension, локальный portable reader использует SQL slice.

Конвертер также читает сохранённые gzip/Zstandard archives через bounded compressed
image без дополнительной raw source copy. Explicit encoding/byte cap и полный набор
source/candidate проверок описаны в [процедуре конвертации](docs/runbooks/delivery.md#изолированная-конвертация-legacy-history-backup).

Команды выполняются из root repository. Создать virtual environment:

```bash
python -m venv .venv
```

Активировать `.venv/bin/activate` на Linux либо `.venv\Scripts\Activate.ps1` в PowerShell. Container installer versions фиксируются отдельно в `requirements-bootstrap.in` / `requirements-bootstrap.txt`; hashes проверяются до установки runtime dependencies. Установить runtime или dev lock:

```bash
python -m pip install --require-hashes -r requirements.txt
# Для разработки вместо runtime-only install:
python -m pip install --require-hashes -r requirements-dev.txt
uv pip check
```

Обновлять locks только при намеренном изменении dependencies:

```bash
uv pip compile requirements.in --python-version 3.11 --universal --generate-hashes --output-file requirements.txt
uv pip compile requirements-dev.in --python-version 3.11 --universal --generate-hashes --output-file requirements-dev.txt
```

## Local run

Скопировать `.env.example` в ignored `.env`, указать существующий token владельца и локальные `STATE_FILE` / `DATABASE_FILE`. Paths в example предназначены контейнеру; для local run использовать абсолютные пути внутри собственного `data/`. Env процесса имеет приоритет над `.env`. Обычные сохранённые owner settings имеют приоритет над initial defaults.

```bash
python -m cryptowatcher check-config
python -m cryptowatcher run
python -m cryptowatcher --version
python -m cryptowatcher diagnostics
python -m cryptowatcher storage
python -m cryptowatcher state-check
python -m cryptowatcher health
```

Существующий JSON требует explicit migration из [state contract](docs/state_contract.md); обычный startup его не перезаписывает. Владелец `233382575`, bot `7523865123`; sender и delivery chat должны соответствовать private chat владельца. Пустая либо неверная конфигурация закрывает доступ. Старые `ALLOWED_CHAT_IDS`, CMC и reset-baseline настройки не активируют дополнительные chats.

## Checks

### Локальные проверки перед push

Для изменений Markdown проверь наличие обязательных документов, локальные ссылки, якоря заголовков
и закрытие блоков кода.

```bash
python scripts/checks.py docs
```

При изменении поведения добавь или обнови тесты с учётом риска. Запусти минимальный
набор для затронутых сценариев и зависимостей в среде с зафиксированными
dev-зависимостями. Например, при правке CI/CD selector можно выбрать сценарий
`python -m pytest -q tests/test_delivery.py::test_unknown_and_mixed_impact_require_code_checks`.
Для автоформатирования Python передай затронутые файлы в `python -m ruff format`.
На точном кандидате выполни отдельные REQUIRED из Validation Plan.
Сначала прочитай сводку. При сбое открой относящийся к нему фрагмент лога.
Успешную проверку повторяй при изменении входов, обязательном повторе или другой
обоснованной причине.

Для обычного PR готовность общего LocalCI не проверяется и профиль не запускается.
Общий LocalCI используется по явному поручению на конкретный прогон полной
регрессии или специальную диагностику.

### Полная регрессия exact main без поставки

Canonical entrypoint: `python scripts/checks.py full`; inventory без выполнения:
`python scripts/checks.py full --plan`. Полный запуск — отдельное поручение владельца,
поэтому обычный CI его не запускает. Workflow `Full regression` (`full-regression.yml`)
при ручном запуске требует вход `expected_sha` с точным SHA `main`, без production credentials.
Прицельный двухволновой сценарий запускается отдельно через `Tiered radar diagnostic`
(`tiered-radar-validation.yml`) на указанном SHA кандидата. Он использует тестовый
Telegram, изолированный контейнер и сохраняет отчёт при провале порогов.

На отдельном Linux/Python3.11 checkout после fresh fetch и безопасногоfast-forward
на точныйmainSHA, с установленными hash-locked bootstrap/dev dependencies, gcc/bash
и локальным Unix Docker daemon:

```bash
python scripts/checks.py full --revision EXACT_MAIN_SHA --report-directory .cache-g1/full-validation-UNIQUE_ID
```

HEAD иorigin/main должны совпасть с переданным40-characterSHA; tracked source чист.
Существующий report directory, Windows/fallback и remote Docker (включая override
черезcontext) отклоняются до тяжёлой работы. Не указывать daemon общегоVPS.
Перед manual Actions запуском сверить included minutes/разрешение на расход;
неизвестный остаток не выдавать за доступный. Workflow имеет предел40min; runner
wall durations в отчёте не являются billable usage.

| Профильный этап | Canonical реализация / результат |
| --- | --- |
| Native | `scripts/build_native.py`, pinned sources и SHA-256 шести библиотек, включая `compressed_vfs.so`. Отсутствие native блокирует этап |
| Static | Тот же `checks.py quality`, включая docs/Ruff/mypy |
| Tests | Тот же `checks.py test`: все discovered tests/recovery/security/async/export fixtures; отдельныйtemp/JUnit |
| Image | Pinned Dockerfile exact SHA + `image_checks.py`:non-root, native, transition/private recovery, backup/hash/restart и storage |
| Package | `package_release.py`: local archive/hash/image load identity round trip; qualification-only, не trusted release |
| Работа под нагрузкой | Две волны закрытий через `scripts.tiered_radar_probe`, SQLite, тестовый Telegram, проверка очереди и срока ACK |

`result.json` содержит environment/revision/tree, inventory, реально выполненные
commands/states/durations, not-run stages, всеpytest skips с причинами и residuals.
Пустой/отсутствующий JUnit не считаетсяPASS. Первый failure останавливает следующие
этапы; partial/skip не выдается за live либо native acceptance. Небольшие reports,
logs/JUnit/manifests/hashes сохраняются; новые тяжёлые package copies удаляются,
собственный unique image удаляется только после identity check. Native binaries,
pytesttemp и обычныйDocker cache остаются явно указанными; global prune нет.

В профиль не входят VPS/load/large-backup приёмка, visual Telegram, реальные
Telegram и длительное наблюдение на VPS: для них нужны свои условия и Evidence.
ОбычныеPR required jobs и post-merge release/CD сохраняют действующие gates;
полный manual профиль их не запускает и не выдаёт себя за поставку.

### Штатные проверки GitHub Actions

`python scripts/checks.py quality` включает проверку документации, Ruff lint/format и mypy.
`python scripts/checks.py test` запускает всю обнаруженную pytest-серию. `python scripts/checks.py all` объединяет эти стадии.
Workflow `CI` (`ci.yml`) на PR использует `scripts/impact.py` для выбора docs
или профиля с `quality`, `test`, нагрузочной проверкой радара, проверкой
образа и пакета. Влияющие на runtime изменения в `main` проходят `Deploy`
(`release.yml`) на точном SHA через штатную проверку `all` и production gates.
Путь `release.yml` — проектное исключение: production receiver сверяет его
с записью GitHub при проверке происхождения артефакта. Имена environment
и SSH credentials сохраняются до согласованной миграции receiver.
Изменения только в профиле полной регрессии, его тесте, selector и документации
проходят PR CI по обычным правилам. При push в `main` для такого набора
`Deploy` завершает работу после `select`; ручная поставка сохраняет полный путь.
Для diff только в корневых `.md` и `.md` под `docs/` `scripts/impact.py`
выбирает документационный профиль. В PR выполняются `select`, `documentation`
и обязательный `ci-required` на актуальном test merge, а `validation` и
`storage-boundary` пропускаются по selector. При push в `main` workflow `Deploy`
проверяет diff, а сборка и `production` пропускаются для этого профиля. Ручной
`workflow_dispatch` у `Deploy` выбирает сборку и поставку, поэтому для проверки
документов применяется `python scripts/checks.py docs`.

Для изменений кода отдельная задача `storage-boundary` воспроизводит две волны закрытия свечей на локальной SQLite с тестовыми транспортами. В отчёте доступны число предложенных и обработанных свечей, задержки приоритетных доставок, состояние очереди между волнами, время CPU и размер файлов. Результат хранится в артефакте GitHub Actions `radar-wave-…`.

## Telegram controls

Настройки → Основные монеты открывает отдельную карточку пары Spot или Perpetual. В ней видны настроенные таймфреймы алертов, запрошенные потоки WebSocket и эффективные пороги цены и оборота. Индивидуальный порог переопределяет общий профиль для этой пары. Выбор 1m/3m меняет быстрые подписки, 5m/15m — только алерты. Алерт с подтверждённым пробоем сообщает порог и уровень отмены сценария на том же таймфрейме.

Опциональный второй личный аккаунт того же владельца получает меню и
копии подтверждённых алертов. Включение — через приватный
`ADDITIONAL_OWNER_USER_ID`. Копии имеют отдельную ограниченную очередь для
визуального ревью и могут пропускаться при сбоях или истечении свежести.

Главное меню содержит шесть разделов: Статус, Радар, История, Дайджест, Настройки и Помощь. `/start` только открывает меню; сохраненный выбор уведомлений не меняется. Старые кнопки/commands и явные on/off actions совместимы. В обычном сценарии не требуется запоминать команды или вводить Event ID. Native command menu показывает основные входы, полный reference с аргументами доступен в Помощи.

Настройки показывают фактические пороги каждого TF. Профиль сначала показывает все заменяемые пороги и окна; явное применение сохраняет текущий custom набор для возврата. Individual parameter input имеет cancel и CAS revision, устаревший ввод не применяется. `/set price_3m 2.5` меняет только3m; `/set price_move_min 2.5` явно устанавливает все4TF. Карточка/рынок ввода без префикса отделены от одновременной работы4TF/обоих рынков. Owner scope применяется отдельной source task, независимо от ожидания REST refresh. Базовые 5m/15m продолжают работу при смене быстрых 1m/3m маршрутов. Для обоих рынков общий предел — четыре дополнительных сокета вместе с ожидающими subscribe ACK. Старый маршрут уступает после подтверждения замены и перекрытия. При неподтверждённом подключении прежний маршрут сохраняется. Недостающие свечи новой темы восстанавливаются по REST; исторический ответ сам по себе не создаёт live-алерт. Диагностика связывает состояние подписок с revision настроек.

Ручные и автоматические пары обоих рынков одного токена делят место в списке. Автоматическая пара освобождает место после истечения актуальности подтверждения либо по достижении общего предела удержания. Ручное закрепление даёт токену приоритет при следующем выборе.

В разделе «История» выберите недавний сигнал, чтобы увидеть причину, таймфрейм, измеренные значения и доступный контекст. Решение об отправке и подтверждение доставки показаны отдельно. В настройках детекторов можно выбрать активные семейства и отдельно указать, какие из них вызывают уведомления.

`Derivatives` в меню или `/derivatives spot/BTC` показывает optional OI/funding/basis с source/units/timestamps и состояниями каждого показателя. Context первоначально OFF; `/enrichment on` и `/enrichment off` сохраняют owner setting без restart. Exact metadata base identity связывает eligible Spot с единственным USDT Perpetual; отсутствие/неоднозначность не угадывается. Ticker cadence1min, OI change5min из двух точек; shared REST budget и current recovery имеют приоритет. Missing/stale context не меняет trigger и не блокирует Spot. Perpetual detectors самостоятельны. Alert сохраняет только доступный до observation cutoff context; текущая карточка отдельно показывает latest snapshot.


`/setlist spot/BTC,linear/ETH`, `/mute linear/BTC 60`, `/unmute linear/BTC`, `/unmute all` сохраняются. Bare symbol выбирает рынок карточки. Неизвестный/запрещённый или недостаточно ликвидный instrument отклоняется без изменения списка. Watchlist multiplier меняется через `/set watchlist_multiplier 0.75`; он применяется к detector trigger thresholds ручных закреплений, liquidity eligibility сохраняется. Invalid effective ratio≤1 даёт diagnostic; значения не подменяются. `/alerts on|off` управляет доставкой; `/alerts on` также возобновляет target после постоянной Telegram error. No-op buttons не создают ошибку. `/sample_alert` показывает демонстрационный composite. Старые CMC/reset callbacks возвращают сообщение об изменении.

Composite использует `100 × (close / previous_close − 1)`, оборот закрытой свечи / среднее предыдущих SMA periods и ticker turnover24h. Все три threshold comparisons включают equality. Price, turnover, breakout и volatility имеют отдельные formulas/directions/strength; `/terms` объясняет их, точные policy — в [spec](docs/product_scope.md). REST использует Bybit response clock, WebSocket — confirm=true и candle boundaries. Invalid/gapped windows ограничивают affected detector до восстановления.

Episodes разделены по instrument/market/direction. Новый detector/TF либо strength≥1.5 предыдущего уведомлённого значения создаёт update; подтверждения объединяются2s. Inactivity2×longestTF или maxlife60min закрывают episode; продолжающееся условие re-arm после2 полных non-signal candles. Events сохраняются независимо от mute, alerts off и Telegram failure. Receipt/retry не освежают event: обычно fresh1TF/expire2TF, breakout2TF/4TF. Expired/historical sources не отправляются как live. Successful notification state меняется только после ack; при потере ack возможен повтор того же delivery identity, это отражено в diagnostics.

## Дайджест

`/digest now` и кнопка «Сводка сейчас» показывают движения за последний настроенный интервал, включая оба рынка и состояние watchlist. Запрос доступен и при выключенном расписании. `/digest` показывает настройки; `/digest on 60` включает, `/digest off` выключает независимо от `/alerts` и mutes. Default OFF/60min; первый digest — следующий закрытый UTC interval. Digest использует оба рынка/все detector events, strongest period episodes и ongoing episodes на момент сборки. Restart отправляет последний завершённый период, фиксирует skipped intervals и сохраняет delivery identity/frozen text. Если ACK неизвестен, интервал получает статус UNKNOWN. Следующий дайджест отправляется по расписанию, а этот интервал не повторяется.

## Docker и delivery

Production использует проверенный immutable image, host `.env` и bind data. Compose требует `CW_IMAGE`, `CW_SOURCE_REVISION`, абсолютные `CW_ENV_FILE` / `CW_DATA_DIR`; пути и существующий project зафиксированы в [runbook](docs/runbooks/delivery.md). Не использовать build на production вместо validated artifact.

Для disposable image checks на Linux с Docker:

```bash
docker build --build-arg SOURCE_REVISION=0000000000000000000000000000000000000000 -t cryptowatcher:local .
python scripts/image_checks.py cryptowatcher:local 0000000000000000000000000000000000000000
```

Production secrets не входят в image/context/logs. SQLite migration и SSH credential bootstrap выполняются по concrete gated procedure. [Одноразовое подключение CD](docs/runbooks/delivery.md#одноразовое-подключение-cd) скачивает проверенные scripts непосредственно на VPS и сохраняет существующий SSH access. Последующие eligible merges доставляются автоматически без ручного переноса файлов.

## Ingestion и диагностика

Metadata refresh10min, liquidity refresh5min, REST budget5req/s/concurrency4, heartbeat20s, reconnect1–60s с jitter. Spot discovery не имеет pagination; linear проходит весь cursor. Eligibility учитывает Trading/USDT/settlement/perpetual/prelisting, известные crypto types и versioned tokenized-gold exclusions; unknown special types quarantined. Ни fixed Top100, ни symbol suffix не определяют eligible universe.

Для каждого рабочего потока в SQLite и памяти хранится до 256 закрытых свечей. При разрыве REST восстанавливает окно расчёта; историческое закрытие не становится новым уведомлением. Диагностика показывает состояние подписок, пропуски, ожидающие задачи и свежесть входных данных.

Размер рабочих файлов, разбиение страниц и измерение между волнами описаны в [инструкции хранения](docs/runbooks/radar-storage.md).

## Проверка волны закрытий

Локальный сценарий подаёт закрытые свечи обоих рынков, использует SQLite и имитирует транспорт Bybit и Telegram. Параметры запуска и ограничения указаны в [скрипте проверки](scripts/tiered_radar_probe.py). Отчёт связывает задержки с каждой волной и отдельно учитывает пропущенные входы, квитанции приоритетных отправок и остаток очереди.
