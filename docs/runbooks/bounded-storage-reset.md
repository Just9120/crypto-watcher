# Ограниченное хранение и разовый reset market history

## Выполненный переход LIGHT-RADAR (30Oct2026)

Владелец разрешил в Goal1 один переход с прежней тестовой market history без
архива/конвертации. Общая policy:72h candles,30d details,12month numeric summaries;
рабочий набор≤35GB и отдельный physical backup/temp reserve. Нормативный scope —
[Project Spec](../product_scope.md). Действующие gates для обычной поставки определяет [процедура schema2](#routine-schema2-backupcd).

Используется существующий receiver/reset flow, не отдельный reset после обычного
CD. После required checks exact PR head installer запускается сначала read-only
preflight с параметрами: `--base BASE_SHA --head HEAD_SHA --pr PR_NUMBER
--receiver-sha256 NEW_RECEIVER_SHA --helper-sha256 NEW_HELPER_SHA
--light-radar-transition --expected-generation LIVE_GENERATION
--expected-runtime-revision LIVE_SOURCE_SHA
--expected-receiver-sha256 INSTALLED_RECEIVER_SHA`; при существующем helper также
`--expected-helper-sha256 INSTALLED_HELPER_SHA`. Значения берутся из primary Git/CI
records и свежего scoped VPS readback, не из примера. Проверяются fixed target
hash, source inode/generation/private signature, env, host/account и отсутствие
конфликтующей операции. Перед execute рассчитывается полный disk peak.

После совпадающего preflight `--execute --approve-reset-test-history` устанавливает
reviewed receiver/helper и arm permit. Существующий известный CONSUMED permit и
helper сохраняются в bootstrap record; ARMED/неизвестные records не заменяются.
Installer не меняет БД и не останавливает бот. Повторная проверка проходит под
неблокирующим deploy lock. Required gates/target/host verification не обходятся.

Только matching merged artifact/tree запускает reset в новой image до старта
нового runtime. Передаются `--discard-test-history --light-radar-transition
--expected-generation EXACT_GENERATION`. Новый режим не запускается через helper
в старой image: для него нужны новые config/storage APIs.

Original private0600 recovery и independent restore сохраняют прежние bytes.
В fresh candidate разрешены только candle_retention_days→3 и добавление persisted
active_detectors (при отсутствии — все5; существующий выбор сохраняется);
configuration revision растёт на1 только при изменении. Thresholds/watchlist/
notification selection/mutes/private preferences не меняются. Horizons/lookbacks
вне новой policy блокируют подготовку до решения владельца, не обрезаются молча.
Receipt содержит exact configuration_changes и исходную/новую private signatures.
Post-start verify_private проверяет эту детерминированную allowlist по generation
model, кроме ранее разрешённого advancing digest cursor. Любая другая private
правка оставляет post-check незавершённым.

Fresh generation получает model=EPISODE_ORIGIN_V2_72H. Повторный reset такой истории
запрещён и новым, и generic legacy discard режимом. Старые working files удаляются
только по исходным identity checks после всех обязательных post-checks; backups,
experiments, другие проекты и TA/Paper не затрагиваются. Private recovery остаётся.
При неуспехе применяется существующий recovery flow; failed post-check не разрешает
удаление прежних working files. Windows tests не заменяют Linux installer/image
checks и runtime delivery evidence.

Ниже сохранены исторические D22 процедуры и compatibility paths; они не заменяют
новую policy и не разрешают повторный reset валидной light history.

## Основание и границы

Поручение владельца от 16 октября относилось к выполненному разовому переходу со старой тестовой истории. При обычном старте и поставке валидная история сохраняется. Действующие правила хранения задаёт [E13](../product_scope.md#e13--компактное-хранение-сроки-и-новый-период-истории).

Target: Contabo167.86.68.98, `/opt/crypto_watcher`, Compose project/service `crypto_watcher`, container `crypto-watcher`. Другие проекты не затрагиваются. Все Docker операции используют локальный daemon socket; SSH host verification и existing deploy lock сохраняются.

## Точный scope reset

Прежний working `/opt/crypto_watcher/data/sqlite/cryptowatcher.sqlite3` и существующие его `-wal`, `-shm`, `-journal` заменяются новой schema2. После успешных post-checks удаляются только эти прежние файлы, временно переименованные в созданный для операции `history-reset-*/discarded-market.sqlite3{suffix}`. Иные имена не допускаются.

Удаляются старые events/revisions/heads/history indexes, episodes/conditions, outcomes/comparisons/sources/context, market metadata/runtime, outboxes/attempts/pending indexes, recovery gaps/cursors, bootstrap/delivery/digest cursors и временный conversion journal. Они не импортируются в новую БД. Новая generation отмечает начало истории; observations до нее не создают episodes/events/live alerts. Bootstrap берет только нужные расчетам lookbacks; analytics явно показывает малый N/missing history.

Сохраняются дословно SQL rows `owner_settings`, `delivery_preferences`, `mutes`, `legacy_import`; runtime preferences `radar:v1:digest-preferences`, `radar:v1:agent:preference`. Только `digest-preferences.next_end_ms` переносится к следующему новому interval, чтобы старый digest не отправился заново. Watchlist, thresholds, profiles, enabled/toggles, пользовательские настройки сохраняются. `.env`, credentials, SSH/GitHub настройки, migration receipt, старые backups/rehearsals/experiments не очищаются и не заменяются.

## Проверки и исполнение

1. Рабочая ветка от проверенного main; required `ci-required` на latest PR revision. Regression suite: analytics equality, replay/restart, pending/delivery, controlled retention cycle, aggregate-before-delete, metering, reset/fault/private restore. Linux image fixture проверяет реальную schema2, сохранность private settings, dbstat и disk backup без API calls.
2. После PASS точный installer [install_history_reset.py](../../scripts/install_history_reset.py) проверяет primary PR/base/head/CI, pinned hashes receiver/helper, текущий runtime/source inode/private signature/config hash. `--execute --approve-reset-test-history` устанавливает root-owned [receiver](../../scripts/deploy_receiver.py)/[reset helper](../../scripts/reset_delivery.py), сохраняя прежний receiver; arm root0600 permit с exact Git tree и predecessor. Операцию уже разрешил владелец; новые параметры/target не подставлять по предположению. Installer не останавливает бот и не меняет БД.
3. Merge по protections запускает trusted build; отдельный production job имеет timeout15min. Общий передаваемый deadline включает checkout/artifact/SSH/backup/reset/post-checks, не продлевается отдельными stages. Весь receiver<=900s, cleanup reserve30s. CI/build выполняются GitHub Actions, на VPS — только delivery/pre/postchecks.
4. Receiver проверяет artifact/source/main/tree/target/lock. Только matching armed permit разрешает пропуск scan/backup **удаляемой тестовой истории**; это не утверждение о ее integrity. Останавливается один старый writer. [prepare](../../cryptowatcher/reset_history.py) читает только private rows, сохраняет private0600 recovery, проверяет его независимым restore и fresh SQLite integrity/reopen. Candidate<=32MiB, CPU1/RAM512MiB/no swap/network none.
5. Перед promotion проверяются закрытый candidate hash, source inode/ownership/отсутствие handles и точные sidecars. Durable record фиксирует начало promotion до rename. Новый container запускается из verified artifact/Compose. Post-checks: source/image/health, fresh usable data, config revision, schema2/generation и полный private readback (кроме advancing digest cursor). Лишь после них прежние working files удаляются по повторной identity check. Permit CONSUMED предотвращает повторный reset.
6. Readback primary deployment record и bounded runtime diagnostics/storage/indexes; counts/bytes/WAL, начальная скорость и extrapolation явно раздельны. Отдельный metadata-only [inventory](../../scripts/storage_inventory.py) показывает backups/experiments/release artifacts. Не ждать месяц и не держать job ради статистики.

## Ошибки и recovery

До promotion при failure запускается тот же прежний container с неизменной рабочей БД. После начала rename автоматический возврат запрещен: проверить exact record/paths; при новом schema2 использовать совместимый forward-fix. Старый schema1 image не запускать на schema2. Failed post-check не дает PASS и не разрешает удалять прежние рабочие файлы. После ambiguous SSH outcome сначала читать state, не повторять reset/installation вслепую. Private recovery остается в operation directory; старую удаленную market history намеренно не обещаем восстановить.

## Routine schema2 backup/CD

### Повторная очистка тестового накопления по разрешению22Oct2026

Владелец явно разрешил удалить текущую рабочую test market history вместо её
сохранения. Исключение касается только working DB и её sidecars; private settings,
остальные backups и файлы прежних замеров сохраняются. Это `EXPLICITLY_GATED`
операция, а не startup behavior или переиспользование consumed reset permit.

После required CI/self-review exact PR head оператор использует проверенный
[fresh_measurement.py](../../scripts/fresh_measurement.py) с
`--expected-source LIVE_SOURCE_SHA --expected-generation LIVE_GENERATION_ID
--approve-fresh-database --discard-test-history --reset-helper REVIEWED_HELPER_PATH
--reset-helper-sha256 EXACT_HELPER_SHA256`. Helper — точный
[reset_history.py](../../cryptowatcher/reset_history.py) из того же reviewed head,
root-owned0644, без secrets; operator root0600. На работающем старом image helper
выполняется через read-only file mount и штатные private/storage APIs этого image.
Перед исполнением сверяются hashes/head/CI и совместимость этих APIs. Canonical
target/host/account/image/generation/config/lock/reserves/deadlines сохраняются.
При явном discard временный контейнер работает с CPU1, RAM512MiB и без swap.
Он читает private state и проверяет только свежую малую БД. Оператор
проверяет память хоста до private preflight и после остановки writer,
сохраняя 1536MiB сверх лимита контейнера. Полный архив и штатный CD
по-прежнему требуют свой профиль с RAM4GiB.

Старой удаляемой истории не приписывается integrity/restore proof и не создаётся
новый полный архив. Проверяются точный predecessor и независимый private restore,
полная integrity/reopen малой fresh schema2, закрытый candidate и его hash.
После остановки одного writer exact working files временно переименовываются;
durable operation record сохраняется до первого rename. Лишь после exact image,
health, generation/config и полного private readback удаляются staged old files
по повторным identity/no-handles checks. До staging failure возвращает тот же
writer на прежнюю БД; после начала staging — exact record/paths и forward recovery,
без blind retry. Private recovery/receipts остаются. Замер автоматически не стартует.

### Обслуживание тестовой истории текущего light radar

Для уже активной модели `EPISODE_ORIGIN_V2_72H` повторное удаление
тестовой истории требует `--clear-light-test-history` вместе с exact
generation, `--discard-test-history`, явным approval и reviewed helper,
описанными выше. Старый обычный reset сохраняет свой отказ. Новый
кандидат сохраняет текущую модель, revision и private state, получает
новое поколение истории. Только digest cursor начинается заново.

Снимок настроек для резервного копирования создаётся штатным модулем
`python -m cryptowatcher.settings_snapshot export --database SOURCE
--snapshot SETTINGS.sqlite3 --owner-id OWNER_ID`. Файл обновляется
транзакцией без смены inode. Он содержит только private state.
Восстановление проверяется через `restore` с тем же снимком и новым
путём `--database`, затем проверяется совпадение hash. Для CloudKeep
выбирается файл снимка. Credentials остаются в отдельной процедуре
защищённого резервного копирования.

### Чистая БД для нового замера с сохранением всей истории

Отдельное поручение владельца17Oct2026 разрешает новую working DB, но требует
сохранить все прежние данные. Это не повтор consumed reset permit: receiver,
его policy и permit не меняются. Сначала обычные PR/CI/merge/CD exact revision.
Затем оператор сохраняет/останавливает только identified capacity observer,
проверяет все его files/hashes и запускает reviewed
[fresh_measurement.py](../../scripts/fresh_measurement.py) из нового exact image.

На подтверждённом host/root, под existing `.deploy.lock`, команда имеет вид:

```bash
python3 fresh_measurement.py --expected-source MERGED_SOURCE_SHA --expected-generation CURRENT_GENERATION_ID --approve-fresh-database
```

Значения берутся из фактических primary CD/runtime records. Script/hash сверяются
с merged source; approval flag выражает уже данное поручение, не новое разрешение.
Операция требует отсутствие active observer/conflicting delivery и disk reserve,
проверяет source/image/project/mount/config/generation, останавливает один writer,
создаёт полную SQLite snapshot copy с full integrity/SHA256 и готовит fresh schema2.
Точный expected generation и hash проверенного архива обязательны для нового
explicit CLI пути reset_history; обычный repeated reset остаётся запрещённым.

Private tables/preferences независимо восстанавливаются/reopen-проверяются.
После отсутствия handles прежние working DB и sidecars переименовываются в
private `fresh-measurement-*/previous-working/`, candidate занимает working path.
Ни один прежний файл не удаляется. Дополнительно остаются qualified archive,
private recovery, candidate/operation receipts. Новый период помечен
`PRESERVED_IN_ARCHIVE`, старые events/queues не импортируются. После запуска
проверяются exact image/source, health, generation/private/config/hash и все
архивы; рабочий bootstrap и его partial coverage явно проверяет следующий observer.

Общий предел операции900s с recovery reserve; проверка archive CPU1/RAM4GiB,
candidate/default guards прежние. До promotion failure разрешает запуск того же
writer на прежней DB. После начала rename — exact record inspection/forward-fix,
без blind retry, overwrite или автоматического restore поверх новых данных.
Проверяющий observer устанавливается после этой операции, один на новый
source/config/generation. Все прежние observation folders сохраняются;
запланированные Codex задачи не создаются.

При недостатке места для второй полной копии explicit `--archive-original`
выполняет прежний full integrity на остановленной исходной БД и фиксирует
SHA256 каждого data file. Эта же проверенная БД/sidecars становится архивом
через exact rename; private candidate готовится до promotion и требует тот же
archive hash/generation. После promotion hashes/identities проверяются снова.
Дополнительная полная копия не нужна; резерв1536MiB для нового накопления
остаётся обязательным. Это не отменяет full integrity или routine CD backup.

Если operator-only исправление нужно для устранения disk prerequisite следующего
обычного CD, его допустимо выполнить из exact reviewed PR head после всех
required CI/self-review, до merge этого hotfix. Отдельно проверяются актуальная
runtime source/image и operator SHA256/head/CI; helper в running artifact должен
уже поддерживать используемый API. После операции hotfix проходит обычный merge/CD
на новой малой working DB. Receiver/permit/protections/budgets не меняются.

После reset автоматические delivery используют full source integrity и SQLite online backup на диске с полной integrity и streaming SHA256. Вся DB в RAM/tmpfs не копируется; cap4GiB/CPU1/no swap остается. Source+backup делят оставшееся время общего900s deadline с резервом переключения/post-checks. При нехватке места/времени stage завершается failure до switch; gates не ослабляются. Желаемые25GB и допустимые35GB не гарантируют полный scan базы соответствующего размера за15min: фактическая скорость и длительность видны в records, превышение требует переработки, не автоматического увеличения deadline.

Retention работает batches через indexes/transactional counters, summaries12 календарных месяцев; routine control не сканирует все DB pages. `storage-indexes` — отдельное ограниченное измерение, размер snapshot помечен временем. Его отсутствие/timeout не считается доказанным размером индексов. Forecast отражает short-window/model limitations и желаемые25,000,000,000bytes и допустимый жёсткий предел35,000,000,000bytes без скрытого сокращения данных. Превышение желаемого объёма в пределах35GB само по себе не блокирует приёмку. Исторические20GB/25GB records остаются snapshots прежних требований. Последующее наблюдение входит в текущую Goal после завершения исправлений и штатной поставки, без нового reset.

## Storage extension3: routine delivery без reset

Класс миграции — additive schema2 layout extension и обратимое кодирование records;
source DB/private settings/history generation сохраняются. До switch действуют full
source integrity и ordinary disk backup/hash/validation под общим900s deadline.
После switch новый writer atomically создает compact expiry/quality tables и
compatibility views, не копируя всю history в startup. Затем bounded repack/drain
с durable progress выполняется обычным runtime; old/new formats читаются совместно.
State/cursor записываются в той же транзакции, что и проверенные replacement bytes;
никакой потери прогресса или восстановления старых событий как новых alerts.

Post-checks: expected source/image/health, оба markets/4TF, owner config/private hash,
прежняя generation, outcomes/Telegram, `storage.repack` progress и свежие samples.
Repack может продолжаться после ограниченного delivery window; это не повторный
backup/конвертация в Actions. Статус IN_PROGRESS показывается явно. После encoding3
writes или view promotion старый binary без обоих readers не является допустимым
rollback: совместимый forward-fix, без DB downgrade/автоматического restore поверх
новых данных. Reset permit не переустанавливается. Бэкапы/эксперименты не удаляются.

Startup recovery сначала дает успешное calculation window каждому market/TF;
одновременно один seed worker на bucket, failed window не считается готовым.
После этого возвращаются обычные live-gap/bootstrap/history priorities. REST budget,
full-universe subscriptions и post-check gate150s/whole CD900s сохраняются.
`startup_recovered_buckets` — diagnostic подтвержденных windows, не замена проверки
fresh data всех market/TF и полного ACK в `delivery_ready`.

### Disk integrity на базе больше2GiB

Disk `state-check` использует уже pinned APSW/SQLite и logical read/write handle с
`query_only=ON`: SQLite пропускает CHECK-constraints при SQLITE_OPEN_READONLY.
Валидатор выполняет полный `PRAGMA integrity_check`, включая CHECK/index/freelist,
держит один согласованный read snapshot и проверяет тот же shared deadline.
Записи SQL запрещены query_only; приложение продолжает использовать стандартный
SQLite writer. APSW позволяет mmap до3GiB вместо stdlib ceiling2GiB; cache128MiB и
существующие отдельные CPU1/hard4GiB/no-swap limits остаются. Это настройка только
валидации, без изменения memory/CPU приложения или900s production gate.

Для больших closed disk backups выбирается тот же validator после закрытия copy
connection и освобождения live WAL snapshot. Полный SHA256/размер, source integrity,
backup integrity и все post-checks сохраняются. Small backups и TMPFS/compressed
qualification не меняются. Qualification17Oct на live2.89GB:57.11s, peakRSS2.95GB,
zero data writes; это snapshot текущего размера, не обещание времени для любой
будущей базы и не доказательство capacity в текущем допустимом пределе35GB. Failed attempt сохраняется; повтор
делается после исправления через новый validated artifact, без bypass/reset.

Для schema2 выше3GiB routine receiver выбирает `NATIVE_DISK_FRAMED` через
`backup --archive-backup --framed-archive-validation --validation-directory`.
Pinned source transaction фиксирует page_count/page_size; native incremental backup
пишет приватный disk snapshot, не compressed VFS. Source transaction закрывается
сразу после copy. Raw SHA измеряется до полного logical-RW/query_only integrity
CHECK/index/freelist/current-head и foreign_key_check, cache128MiB/mmap3GiB внутри
прежнего4GiB cgroup/CPU1/no swap. Неполная/просроченная проверка блокирует switch.
Закрытый raw snapshot кодируется в standard ZSTD64KiB frames с checked index в
skippable frames; digest измеряется повторно. Независимый closed-file reopen
декодирует все bytes и сравнивает raw SHA; отдельно измеряется archive SHA.
Старые64KiB records с4/8/16KiB subframes читаются прежним API; bounds/CRC/весь output
без trailing bytes проверяются. Обычный ZSTD restore возвращает точные SQLite bytes.
Новый raw duplicate удаляется только после полной сверки и проверки его identity;
private receipt остаётся. При failure сохраняются raw/partial archive/receipt;
source, private settings, generation и старые archives не меняются.
Admission явно включает raw bytes: archive bound — min(raw+format overhead,
free−raw−6GiB reserve−1GiB concurrent headroom). Reserve контролируется при copy и
encoding. Этот путь требует временного диска и полного измерения CPU/file/anon/I/O
на VPS; уменьшение cache само по себе не является proof стабильности.
Receiver/Actions требуют truthful mode/basis/cache/mmap/raw bytes/cleanup/reserves.
Все этапы делят прежний prep deadline с резервом210s на switch/recovery/post-checks
внутри900s, без fallback или ослабления integrity. Schema2 до3GiB сохраняет disk
path, schema1 — RAM path с cap3GiB. Бот не получает новых resource settings.

## Явное включение shared storage без сброса истории

Эта операция относится к CAPACITY25 и не повторяет reset. До production нужны
qualification текущего source/image, retention/public equality, capacity и
обязательные gates из [CI/CD Rules](../../ci-cd-rules.md) и [процедуры поставки](delivery.md). Новый формат сам
не устанавливается при открытии Store или обычном startup. Сроки хранения,
generation/config/private state, прежние archives и файлы замеров сохраняются.

На проверенном target сначала прочитать `python -m cryptowatcher shared-storage-status`
из exact нового image с текущими `--database` и `--owner-id`. Это readonly pinned
snapshot: source revision, generation, configuration revision, private SHA256 и
layout/work header и `source_columns.enabled`. Он не подтверждает full integrity,
capacity или readiness. Старый image без typed boolean source status не подходит
для текущей adoption: operator отказывает до stop/backup.
Сверить source с image/CD record; сохранить token в private operation record.

Включение выполняется под existing `.deploy.lock`, после проверки отсутствия
conflicting delivery/active observer и остановки только identified writer.
Canonical host orchestration выполняет [enable_shared_storage.py](../../scripts/enable_shared_storage.py):
проверяет Linux/root/host, exact target SHA/permissions, private env, unit/image/mount
и единственную successful CD запись. Readonly token сверяется до stop; private
operation record создается до изменения сервиса, затем atomic phases, image/helper
hashes, backup и post-check evidence сохраняются в `rehearsals/shared-storage-*`.
Script и его pure container-arguments dependency `fresh_measurement.py` перед запуском
сверяются с merged source; reset/fresh/discard functions не вызываются.

```bash
python3 enable_shared_storage.py --expected-source MERGED_SOURCE_SHA --expected-generation CURRENT_GENERATION_ID --expected-configuration-revision CURRENT_CONFIG_REVISION --expected-private-sha256 CURRENT_PRIVATE_SHA256 --expected-target-sha256 CURRENT_TARGET_SHA256
```

Host script держит existing deployment lock, отказывает active capacity observer,
создает только новый backup и private operation record. После ambiguous stop
сначала читает state. При сбое offline candidate сначала подтверждает его exact
name/image/отсутствие Compose ownership и stop/absence, затем при необходимости
запускает тот же identified container. Чужой/неизвестный candidate не останавливает
и второй writer поверх него не запускает. После failed health/private post-check
сохраняет FAILED; повторной поставки/сброса и удаления файлов не выполняет.
Использовать canonical offline container constraints из [поставки](delivery.md):
exact image/project/data/env/owner, read-only rootfs, no network, CPU1/RAM4GiB,
без повышения ресурсов и новых расписаний. Весь stop/backup/adoption/start/post-check
должен укладываться в900s с прежним запасом recovery; timeout CLI ограничить
фактическим остатком за вычетом start/post-check/recovery, не выдавать ему новые900s.

```bash
python -m cryptowatcher enable-shared-storage --database /data/sqlite/cryptowatcher.sqlite3 --owner-id OWNER_ID --destination /data/sqlite/backups/UNIQUE_PRE_SHARED.sqlite3 --expected-source MERGED_SOURCE_SHA --expected-generation CURRENT_GENERATION_ID --expected-configuration-revision CURRENT_CONFIG_REVISION --expected-private-sha256 CURRENT_PRIVATE_SHA256 --timeout-seconds REMAINING_CORE_SECONDS
```

Все uppercase значения берутся из fresh primary records/token и remaining budget,
не являются defaults. Destination и sidecars должны отсутствовать; проверить место
под обычный полный backup. CLI берет exclusive RuntimeLease, отказывает работающему
writer, сверяет current source/schema/generation/config/private до backup и повторно
перед DDL. Только COMPLETE backup допускает guarded layout2, затем layout3
и source marker2 с конечной initial boundary. Нормальные startup/delivery сохраняют
существующие markers; source marker2 вводится только этой явной операцией.
Ни одна прежняя строка/файл не удаляется; исходная history generation не меняется.
Fresh reopen подтверждает identity и exact schema. Initial scan/publication затем
продолжаются существующим bounded maintenance worker; baseline их не пропускает.

После неизвестного исхода/ошибки сначала читать layout и operation/backup records.
Известная частичная layout2 остается читаемой новым artifact; требуется forward
recovery, без старого image, сброса БД и слепого retry. COMPLETE layout3 вместе
с enabled source columns повторно проверяется и возвращает ALREADY_ENABLED
без нового backup/перезаписи и без снятия writer switch0. Layout3 с прежним
source marker проходит обычную guarded backup/adoption, а не NO_CHANGE.
SB3 затем вводится existing bounded worker с полной equality/rowid/lease/CAS
проверкой, atomic rollback и initial scan/reclaim gate observer.
Не удалять incomplete backup. Запускать только тот же проверенный
совместимый image; подтвердить source/private/generation/config, health/readiness,
работу sources/queues и bounded maintenance. Отсутствующий required post-check не
считать успешной операцией. Сам CLI не управляет контейнером и не запускает observer.

## Измерение ёмкости и конечное24h наблюдение

Canonical команды из root, existing env/owner binding:

```bash
python -m cryptowatcher capacity
python -m cryptowatcher capacity --capacity-ledger --capacity-cohorts
python scripts/rehearse_retention.py --database PATH_TO_NEW_DISPOSABLE_DB
```

Первый вариант читает постоянное число counters/состояний/files. Deep flags — явные
разовые snapshot scans: runtime ledger50s, prospective cohorts60s, physical dbstat10s,
quality count5s; timeout дает PARTIAL/UNSET, не нулевой размер. Sequential rowid
используется только внутри read snapshot, не как persistent cursor. Logical payload/
key bytes не являются физическими страницами. Файл БД уже включает индексы и свободные страницы. Рабочий total складывается из DB,
WAL, SHM и rollback journal. `physical_page_accounting` согласует table, index, freelist
и прочие страницы внутри SQLite snapshot. Разница между этим образом БД и файлом
на диске показана отдельно, поскольку WAL может содержать ещё не перенесённые страницы
или ожидаемое усечение файла. Прибавляются только сами sidecars. Размеры файлов и
host blocks снимаются отдельно от SQL snapshot при живом writer.

`forecast_explanation` раскладывает текущую episode/member модель, выделяя
actual working files, free pages, sidecars и page overhead без повторного добавления
indexes. Частоты берутся только из samples одной settings/history generation;
старые samples сохраняются отдельно. Описание counters/коэффициентов/ограничений —
в [архитектуре](../architecture.md#прогноз-фактически-включённой-модели).
Prospective cohorts новой methodology2 считают уникальные episode origins и
membership отдельно; group N непригодны для сложения между overlapping groups.
Это metadata-only bounded explicit probe, не доказательство годовой population mix.
Legacy methodology1/CQ5/comparator fixtures сохранены как compatibility evidence,
не задают forecast новой модели. В capacity поле backup_space показывает текущий
размер pinned snapshot, свободные байты на томе копии и два сценария роста:
точечный прогноз и допустимый предел рабочего набора. На общем томе прирост
работает против свободного места. Для framed copy показаны отдельные пределы
входа и размещения без компрессии. Объём будущего raw snapshot принят равным
всему рабочему набору сценария, включая журналы, как консервативное допущение.
Проекция относится к месту, длительность и восстановление проверяются
отдельно. Фактический framed backup фиксирует размер raw+archive до удаления
raw и свободные байты до capture и при наличии обеих копий.
Общие источники72h; только реально использованные
inputs имеют30d detail leases. При недостаточном usage window forecast консервативно
предполагает все inputs использованными; никто не сокращает данные ради оценки.
`net_growth_after_cleanup` требует сопоставимые точные source/config/generation,
две согласованные инвентаризации страниц и свежую уборку с монотонными счётчиками.
Отчёт показывает signed delta по страницам и файлам, темп в байтах за сутки и отдельную
модельную оценку при настроенных TTL. Один снимок допускает только инвентаризацию.

После prolonged downtime сначала архивируются overdue details пакетами. Episode
membership/origin и shared numeric result не удаляются, пока не обработан последний
parent, даже если его deadline уже прошёл. Это не продление доступности API заTTL:
period filters сохраняются. Summary GC сообщает фактический progress, поэтому конечный
rehearsal drain не останавливается на очередном незавершённом пакете. Repack, callbacks
и delivery не должны превращать такой остаток в новое исследование или уведомление.

Runtime repack первые600s процесса получает один прежний40ms slice за независимый1s
tick, с отдельным transaction/checkpoint и scheduler yield. После startup при
coverage>=95%, ingestion age<=5s, poll age<=120s, analytics OK/age<=60s и отсутствии
фактических live REST requests допускает до4 таких slices. Общий intended wall cap
200ms; readiness/live priority перепроверяются между slices. При потере условий
дополнительные slices не выполняются, startup/current recovery guard сохраняется;
отдельный SQLite I/O/commit может выйти за time check. COMPLETE прекращает slices.
При возрасте30s очередь каталога или context tiles получает первую фазу
каждого второго существующего40ms slice. Выбор идёт по старейшей записи.
Остальные slices продолжают с сохранённого phase cursor. Context preflight проверяет точку до
группировки без временной lease allocation. Публикация группы по-прежнему
проверяет исходные lease/digest, совместимость формата и полный readback.
Живые ticker-группы становятся готовыми при 52–64 точках по стабильному ID
потока. При минутной записи это разносит упаковку по времени. Для старых
точек, начального переноса и остальных видов контекста сохраняются действующие
границы. Публикация вмещает до64 точек, включая полный пакет, если он уже
доступен. Обновление известного enqueue trigger атомарно и сохраняет оба
timestamp существующих задач. При одновременной очереди упаковки и истечения
срока плитки получают первую фазу по очереди. Порядок следующего среза хранится
в checkpoint. Порог60s, интервалы измерения и admission
при live recovery сохраняются.

В уже существующем1s callback successful fresh retention backlog получает до4
calls/0.5s admission с yield/recheck между calls, после600s startup и initial
reclaim. Каждый call сохраняет50ms admission/atomic archive-before-delete;
начатый event/SQL не обрывается по таймеру. Analytics и priority сериализованы
одной retention lock. Нового scheduled callback/host task нет. Пока backlog
подтверждён, один40ms repack slice сохраняет transfer/GC, но откладывает только
последующую parent-bundle compaction; pending_work не скрывается. Initial reclaim
не откладывается, нормальная compaction возобновляется после backlog. Worker
failure виден в diagnostics/capacity и запрещает clean baseline; regular success
восстанавливает работу. Native one-CPU throughput проверяется отдельно от local
microbenchmark; RAM/CPU и CD/observer budgets не увеличиваются.

Durable rotation phases сохраняет fairness после slow SQL и restart; каждая phase
использует остаток общего deadline, не создает новый таймер внутри slice.
Records/decision heads/quality используют fixed rowid interval и durable next ID,
с прежним logical key floor для продолжения начатого ранее прохода. Дополнительные
headers вне scope учитываются в rows_scanned; payload для них не загружается.
Новые записи сохраняются сразу в current format и не расширяют physical interval.
Display cursor после перехода не задаёт остаток: для оценки используй next ID/high
water, а не key>cursor. Разность ID — верхняя граница позиций, не число записей при
удалениях/sparse IDs; точный count требует отдельного bounded запроса.
Обычный restart продолжает durable position. schema_version только читается;
DDL/VACUUM инвалидирует physical position и вызывает conservative recheck с тем же
logical floor, без потери преобразованных данных. Production VACUUM этим flow не
разрешается и не запускается. Budget/RAM/cache и обычные backup/CD остаются прежними.
Это не полный scan внутри одной транзакции, не CI job и не изменение900s CD gate.
Backfill имеет отдельный bounded batch job и прежний shared REST limiter/live priority.
Оба maintenance jobs ждут fresh usable OK/DEGRADED poll и нулевой live bootstrap/recovery/blocked
queue. При transient live recovery уступают диск, затем продолжают durable progress.
Если заявленному outcome с действующим hold нужна ровно последняя закрытая
минутная свеча активного потока, тот же live worker поднимает её выше
обычной recovery в существующей очереди. Startup buckets, общий лимит REST,
приоритет источников и проверка доступности всего диапазона сохраняются.
После первого полного режима при занятом live recovery запрос источника
outcome с ожиданием от 20 с получает одну ограниченную попытку в общем REST
лимитере. Срочное восстановление последних свечей сохраняет приоритет,
а поток с уже ожидающим или выполняющимся live recovery исключается из
этой попытки. Приём, удержание окна, фиксация данных и retry общие.
Недостающая ровно последняя минута при первом расчёте молодого outcome
запрашивается сразу. До текущего30s source grace durable job остаётся PENDING.
Локально записанная свеча допускает немедленный retry. Recovery может разбудить
тот же job по существующему hold, даже если первая версия результата ещё не
опубликована. При истечении source grace или неполноте другого участка выдаётся
обычный INCOMPLETE. Исходный due/admission, freshness и SLO-метки сохраняются.
Новый PASS CD меняет expected source observer: завершить только прежний identified
WAITING_STABLE unit после readback, сохранить его records, запустить один observer
из нового exact image в новой private folder. Существующую baseline другого source
не продолжать; gates stability/12h wait/24h observation остаются прежними.

Для24h используется reviewed `scripts/observe_capacity.py`, также включенный в image
как `/app/operator/observe_capacity.py`. После PASS CD operator извлекает этот файл
и соседний `/app/operator/storage_inventory.py` из точного running artifact, сверяет SHA-256 обоих
с merged source и запускает один
transient unit `cryptowatcher-capacity-*` на установленном target. Никаких producer/
Telegram/config writes. Metadata — отдельная root-owned0700 папка
`/opt/crypto_watcher/observations/capacity-*`, файлы0600; они не входят в рабочую БД.
Existing directories/status с другим source/schema и symlinks отклоняются.

Sample cadence5min; до старта нужны минимум два последовательных samples и не менее
30min непрерывной устойчивости без bootstrap/
ingestion recovery/gaps и отдельной analytics-gap-pending queue, с полными ACK,
current analytics и COMPLETE repack/admission. Analytics queue проверяется одним
indexed existence lookup с LIMIT1, без count/scan. Нормальные ожидающие наступления
outcome horizons сами по себе не являются backfill и не блокируют baseline.
Порог 60 с для outcome считается от более позднего из двух моментов, закрытия
исходного горизонта и фактического отбора в пул. Recovery считает служебное
ожидание с момента первого запроса на уже закрытый диапазон. Повторные попытки
и объединение диапазонов сохраняют исходное начало обслуживания. Возраст
свечи или горизонта виден в `max_completed_due_lag_ms`, а максимальное
фактическое ожидание — в `max_completed_service_lag_ms`. Observer блокирует
окно по timestamp фактического нарушения. Telegram ACK отсчитывается от
закрытия сигнальной свечи. Каждая действительно допущенная приоритетная доставка
попадает в минутную когорту ровно один раз, при admission или повышении обычной
доставки до priority. Терминальная ошибка, истечение pending и неизвестный ACK
остаются в знаменателе. Ретрай и последующий restart не создают новый admission.
ACK другого окна и старой неподтверждённой записи не увеличивает числитель.
Значимое приоритетное обновление эпизода допускается отдельно, если обычная
доставка уже вне окна объединения или ждёт retry. Текущая отправка завершается
в единственном Telegram sender. Приоритетное обновление получает первую попытку
до следующей обычной попытки того же эпизода. Обычная доставка сохраняет текст,
идентификатор и срок retry. Её более поздний ACK не заменяет baseline нового
подтверждённого обновления.
`priority_ack_window` берёт ровно сутки от первой границы минуты после baseline,
снимает финал после 60-секундного запаса и показывает admitted, on-time, late,
без ACK, ошибки часов и максимальный фактический lag. Нулевая когорта и пропуски
evidence оставляют AC-07-08 открытым. Для settle короткий sample проверяет зрелые
минуты и заканчивает 30-минутное окно после истечения срока ACK для последней минуты.
Пробел более 10 минут либо обратный ход часов прерывает чистый интервал.

Для ограниченного наблюдения за каталогом снимите read-only `python -m cryptowatcher
capacity` до и после сопоставимых волн закрытия свечей одного развёртывания.
Сохраните исходные JSON с `catalogue_service.captured_ms`, SHA, history generation, configuration revision
и runtime instance. `cryptowatcher.capacity.interval(before, after)` возвращает
`catalogue_service` с дельтами двух снимков. Для сравнения волн используйте одинаковые
длительность, фазу закрытия свечи и режим нагрузки. Дополнительный запуск,
перезапуск сервиса и deep scan для этих метрик не нужны.

- `admitted` и `retired` — число добавленных и удалённых строк inbox по
  транзакционным счётчикам. `retired` включает удаления при retention и каскадах.
  Разность совпадает с изменением `pending`. `examined` — посещения строк
  обработчиком, включая повторные и отложенные. Возраст старейшей оставшейся
  записи виден в `oldest_pending_age_ms_end`.
- Времена — дельты накопленных показателей между опубликованными снимками
  `repack_worker`. Границы публикации приведены отдельно от границ счётчиков.
  `retired_in_service` считает удаления по тому же транзакционному счётчику
  только внутри подтверждённых COMMIT вызовов обработчика inbox.
  `sql_call_wall_ns` включает SQLite execute/fetch, преобразование строк и
  callbacks SQLite. `outside_sql_wall_ns` — остальное wall time того же вызова
  обработки inbox, включая scheduling процесса и явный BLOB API portable path.
  `shared_commit_wall_ns` — COMMIT всего среза repack, в котором обслуживался
  непустой inbox. Он общий для выполненных в срезе фаз.
- `backlogged_gap_wall_ns` идёт от конца предыдущей обработки inbox до начала
  следующей, если хотя бы одна строка оставалась в очереди весь промежуток.
  В это время входят другие фазы среза, COMMIT и ожидание запуска. Категории
  пересекаются по времени. `gap_buckets` показывает число закрытых промежутков
  в непересекающихся диапазонах с указанными включительными верхними границами
  в миллисекундах. `open_backlogged_gap_ns_end` показывает незакрытый промежуток
  на финальном снимке при том же условии. Для первого ожидания после пустого
  inbox используйте возраст записи. Нулевое число измеренных промежутков
  оставляет длительность ожидания неподтверждённой.

Закрытый пропуск outcome в обычном минимальном хвосте live recovery повышает
приоритет существующей задачи по этому потоку. Это сохраняет общий REST
лимитер и dedup. Исторические страницы и диапазоны за пределами хвоста
сохраняют собственный путь восстановления.
Также обязательны healthy named ingestion tasks, согласованные active streams /
groups/sessions/connections, обе readiness flags и свежие metadata/tickers обоих
рынков:600/300s +60s request/reconcile grace, включая возраст самого snapshot.
Каждый ACKed subscription принадлежит RUNNING task с receipt<=90s и clock skew<=5s.
Свежий heartbeat/общий WS snapshot не заменяет эти проверки; старый runtime без
таких diagnostic fields получает явные reasons и не принимается как clean.
Дополнительно `ingestion.confirmed_sources` измеряет реальные закрытые свечи всех
активных streams в уже загруженных bounded windows: unknown/late counts, ближайший
deadline и максимум20samples. Следующая ожидаемая закрытая свеча должна поступить
за30s; свежие частичные WS updates не заменяют ее. Observer учитывает возраст
snapshot при проверке deadline. Missing/неполный summary либо неверный clock дают
`CLOSED_SOURCE_UNKNOWN`/`CLOSED_SOURCE_CLOCK_UNKNOWN`, опоздание — `CLOSED_SOURCE_LAG`.
Режим чтения WS сохраняет65s timeout и ограниченный transport queue: buffered
messages обрабатываются без отдельного recv-task на кадр, с yield не позднее
16кадров или5ms работы. Cancellation при завершении recv должна сохраняться;
subscription shutdown budget15s и close timeout5s не увеличиваются.
Короткий read-ahead существующего пакета выполняется одной дочерней задачей.
Штатный10ms deadline этой задачи завершает сбор группы кадров и сохраняет
здоровую подписку в RUNNING. Реальная отмена распространяется на текущий
recv и остаётся видимой для scope/readiness. Первое чтение с65s timeout
сохраняет прежний путь reconnect.
При отложенной плановой смене scope той же owner revision worker восстанавливает
отказавшие задачи в текущем составе. Здоровые группы сохраняются до безопасной
смены после подтверждения свечи. Прерванное применение нового scope и явное
изменение настроек сверяются сразу.
Время завершения bootstrap/repack фиксируется как observed, не выдуманный exact end.
Ожидание ограничено12h; затем WAIT_LIMIT_REACHED с причинами. После baseline —24h
плюс выравнивание до минуты и срок ACK. Deep scans только на baseline/final.
Обычные samples не обходят runtime/quality/indexes и не сканируют директории.
Они проверяют доступность каждого заявленного тома и состояние соседних cgroups.
Каждый sample содержит app cgroup v2 CPU/memory/I/O, доступную память и pressure
на хосте, текущее место копии и последнее состояние Telegram. Final сравнивает
монотонные счётчики одного runtime и сохраняет пиковые значения и минимумы в
точках выборки. CPU и I/O включают работу probe в cgroup приложения. I/O записан
по устройствам, без суммирования разных уровней block stack. Отсутствующие
счётчики отмечаются явно и блокируют clean observation. Квоты в backup и
validation containers не являются квотами рабочего Compose-сервиса.
Probe: readonly, nice15, address space256MiB, CPU90s, wall145s; обычные runtime/
maintenance RAM4GiB/CPU1 и backup/CD900s не изменяются. Host unit имеет отдельный
малый memory/CPU limit и конечный RuntimeMaxSec; GitHub Actions не ожидает observation.


Для зрелого каталога методология 2 читает индекс первых ревизий и текущих
голов эпизодов. Штатный repack заполняет индекс до зафиксированной границы
пакетов. Транзакционные отметки изменений включают вставку, истечение и
переключение головы. Deep probe накладывает ещё не применённые изменения и
горячие записи на том же снимке, сверяет численность с каталогом и группирует
по исходному дню и горизонтам каждого эпизода. Для deep probe observer
передаёт `SQLITE_TMPDIR=/data/sqlite` до запуска Python. Временные файлы
SQLite используют том базы и очищаются при выходе. Исходная БД открывается
readonly. Для ручного deep probe внутри контейнера передаётся та же переменная
среды при запуске процесса. `/tmp` контейнера ограничен 16 МиБ. Неполный индекс на зрелой базе,
неподтверждённая численность, отсутствующий origin и исчерпание времени оставляют
boundary отклонённым. Сроки, ресурсы probe и обычный интервал проб сохранены.

### Физический учёт и пиковое место

Подготовь один проверенный root-owned JSON с правами0600, отдельно от source и
observation folder. Значения относятся к точному target. Пути идут к фактическим
объектам без symlink roots и без перекрытия разных категорий. Проверь фактический
лог-driver, активные и ротированные логи приложения и каталог Docker. Добавь базы
снимков настроек рядом с SQLite, их sidecars и private recovery, если они есть.

| Поле JSON | Содержимое |
| --- | --- |
| `database` | Абсолютный путь working DB |
| `volumes` | По записи `{"path": "/реальный/путь", "neighbor_reserve_bytes": 123}` на файловую систему, включая Docker и том копий. Размер резерва берётся из согласованных ограничений соседей |
| `paths` | Массивы проверенных путей для каждого из `application_logs`, `backups`, `private_settings`, `temporary`, `experiments`, `release_artifacts`. Пустой массив допустим после сверки отсутствия категории |
| `neighbors` | Имена соседних служб и их фактические cgroup v2 paths под `/sys/fs/cgroup/`, без значений конфигурации |
| `phases` | Словарь фаз из таблицы ниже. Каждый компонент задаётся как `{"volume": "имя", "bytes": 123}` на основе измерения или проверенной верхней оценки |

| Фаза | Дополнительные одновременно занимаемые файлы в расчёте |
| --- | --- |
| `maintenance` | `raw_copy`, `archive_copy`, `temp_files`, `writer_growth` |
| `deploy_before_switch` | `artifact_zip`, `bundle_tar`, `image_archive`, `loaded_image`, `raw_copy`, `archive_copy`, `temp_files`, `writer_growth` |
| `rollback_after_failed_switch` | `staged_database`, `temp_files`, `journals`. Расчёт одновременно сохраняет файлы и копии предыдущей фазы deploy |
| `restore` | `loaded_image`, `restored_database`, `temp_files`, `journals`. Дополнительно считается restore с сохранением файлов неудачной поставки |

Нулевой компонент требует подтверждения отсутствия новой аллокации. Например,
переименование на том же томе не создаёт вторую копию, а существующая проверенная
копия уже учтена в текущем занятом месте. Порог receiver `3 × ZIP + 512 MiB`,
запас действующего backup режима и резерв соседей проверяются на фактических томах.
При неизвестных размерах, недостаточном месте или неподтверждённой привязке stop
до switch. Физический итог исходит из allocated blocks с dedup по device/inode.
Для hardlink между копией и экспериментом физический объём относится к копии,
а apparent bytes и число алиасов видны отдельно для каждого пути.
Residual показывает прочее занятое место, включая соседей и метаданные FS.
Отдельно сверь shared extents, актуальность bind mounts и текущее свободное место.
Перед самим обслуживанием используй свежий снимок, даже если ранее расчёт сходился.

Способ очистки предрелизных копий `pre-*` ручной. Receiver сохраняет их после
поставки и при сбое. Автоматического prune и утверждённого календарного срока
ротации нет. Владелец отдельно согласует перечень и срок. Удаление допускается
только по такому поручению после PASS новой поставки, подтверждения backup bindings
и воспроизводимого восстановления. Последняя проверенная совместимая копия и
копии, связанные с незавершённым rollback/restore, сохраняются. В расчёте пика
все имеющиеся файлы считаются существующими до подтверждённой ротации.

При сбое после switch сохрани `deployment.json`, candidate и предыдущие receipts.
Сверь exact artifact, предыдущий совместимый image, target/mount, пути и SHA-256
копий, generation и конфигурацию. Восстановление проверяется на отдельном пути с
full integrity, readback истории и owner settings. Действующий writer и рабочий
файл меняются только по отдельной reviewed процедуре. Наличие копии или
вычисленный запас сами по себе не подтверждают rollback на общем томе.

Для одиночного расчёта используй JSON от штатного read-only `capacity` точного
runtime. Legacy `storage_inventory.py --app` остаётся для старого краткого обзора.

```bash
python3 "$STORAGE_INVENTORY" --manifest "$INVENTORY" --capacity-json "$CAPACITY_JSON"
```

После сверки файлов оператора и отсутствия другого активного observer оператор
запускает согласованный transient unit. `OBS_DIR` — новый абсолютный
`/opt/crypto_watcher/observations/capacity-*`. `OBSERVER` — абсолютный путь
извлечённого скрипта рядом с `storage_inventory.py`.

```bash
systemd-run --unit="cryptowatcher-capacity-$RUN_ID" \
  --property=RuntimeMaxSec=37h --property=CPUQuota=25% --property=MemoryMax=256M \
  /usr/bin/python3 "$OBSERVER" --directory "$OBS_DIR" --expected-source "$MERGED_SHA" \
  --inventory-manifest "$INVENTORY" --inventory-sha256 "$INVENTORY_SHA256"
systemctl show "cryptowatcher-capacity-$RUN_ID" -p ActiveState -p SubState -p ExecMainStatus
```

`result.json` содержит ACK, измеренный прирост, прогноз TTL, input inventory,
пики всех фаз, минимум sampled free и соседние cgroup evidence. `FAIL` оставляет
приёмку открытой. `OPERATOR_REVIEW_REQUIRED` означает, что автоматические условия
наблюдения сработали. Подтверди health и штатные операции соседей в сопоставимом
окне, а также отдельный результат rehearsal rollback/restore.

Status/каждый sample/baseline/final/result сохраняются atomically. Restart host observer
продолжает ту же baseline; source change завершает наблюдение как invalidated/failure.
Три подряд probe failures прекращают loop. Ошибка внутри24h отмечает interruption;
короткие пропуски между5min samples могут быть не замечены. Короткому/нестабильному
интервалу не присваивается устойчивый суточный темп. Interval report содержит physical
DB/index/WAL deltas, logical namespace deltas и cumulative cleanup counters; отсутствие
полного boundary ledger явно UNSET. Даже успешные24h и controlled-clock tests сами
по себе не подтверждают population mix следующего года или соблюдение текущего предела 35 ГБ.

`sample-attempt-NNNN.json.probes` сохраняет каждый из максимум4quick calls до
baseline и единственный call после него: номер, время начала, PENDING, затем
полный snapshot либо sanitized ERROR/timeout/returncode. Ошибка поздней
перепроверки не удаляет предыдущие snapshots; restart завершает PENDING subprobe
как INTERRUPTED вместе с sample. Старые attempt files без `probes` остаются readable.

Каждый deep boundary имеет отдельный `baseline-attempt-NNNN.json` либо
`final-attempt-NNNN.json`: PENDING до probe, полный snapshot/blockers и решение
после него, sanitized error class/returncode при failure. `status.phase` показывает
текущую фазу; `last_sample_blockers` относится только к quick sample,
`last_baseline_attempt`/`last_baseline_rejection` — к реальной deep проверке.
Отклонённый snapshot не удаляется при сбросе stable counter. Restart сохраняет
in-flight attempt как INTERRUPTED и безопасно возвращается к прежним gates;
exception body/command/stderr/env не публикуются. Ранее потерянные причины нельзя
восстановить по пустому last_blockers: такой исторический пробел явно отмечается.

Исторический rehearsal моделирует 62 weekly epochs, settings changes, restart,
partial horizons, all markets/families/TF и прежний срок свечей 35 дней.
Действующие сроки определяет [Project Spec](../product_scope.md#e13--компактное-хранение-сроки-и-новый-период-истории). Numeric/comparator facts
сравниваются как точные multiset; private settings сохраняются. Это структурное
доказательство finite retention, не имитация непрерывного universe или load/SLO.
Отдельный regression case проверяет20 comparator windows и несколько methods.
