# Настройка и исправление CI/CD

Читай §1–2 для основного порядка работы. Остальные разделы подключай по задаче. Повседневный flow, Goal и объём поставки определяют [AGENTS.md](AGENTS.md) и поручение. Команды, окружения и gates бери из действующих workflows, настроек и процедур проекта.

## 1. Границы CI, CD и окружений

Три штатных профиля GitHub Actions — `CI`, `Deploy` и `Full regression`. Для проектов без deployment применимость `Deploy` определяется scope и контрактом проекта.

1. **До push** действуй по AGENTS.md. Закрой отдельные REQUIRED до push на точном кандидате. При недоступности LocalCI переходи к обычному PR и штатному GitHub CI без ожидания восстановления среды. Запиши маршрут и причину. Стадии CI-only обоснуй требованиями среды в Validation Plan. Подтверждённый сбой проверки проекта и недоступность отдельно требуемой проверки оставляют соответствующий этап открытым.
2. **`CI`** запускается при открытии обычного PR и обновлении его ветки. Выполни базовые обязательные проверки и проверки затронутого поведения по canonical selector на точном кандидате. До merge дождись required checks и применимого review. При сбое исправь затронутое в той же ветке и отправь один сгруппированный push за цикл. Соблюдай protections.
3. **`Deploy` после merge.** выполни необходимые проверки `main` по контракту проекта, с подтверждённым reuse по §3, где он применим. При влиянии на runtime или входы поставки поставь точную merge revision или её артефакт в согласованную среду. Подтверди работающую версию, health/readiness и прикладной smoke. Правка документов без такого влияния проходит свой gate без CD.
4. **`Full regression`** — весь применимый поддерживаемый набор только по явному запросу владельца на конкретный прогон. Используй точный SHA назначенной проектом ветки (сейчас `main`). Появление `master` или `development` само по себе не меняет назначенную ветку. Запускай локально при готовом профиле либо вручную в GitHub Actions через `workflow_dispatch`. Полная регрессия сама по себе не запускает CD, аудит или пересчёт готовности.

Разделяй PR validation и изменение окружения по triggers, jobs, credentials и permissions. Для сред установи target, назначение и protections. Неизвестный target или недоступный gate оставляет действие открытым. Для переносимых jobs используй Linux по умолчанию. Платформенные проверки запускай на нужной ОС, по возможности отдельной job без несоразмерного setup.

## 2. Validation и merge gates

В новом проекте в первом PR с кодом обеспечь минимальный CI с применимыми build/static checks и tests реализованного поведения. Настройка pipeline и CD входит в согласованный implementation scope. В Validation Plan укажи состав, этап и окружение проверок. Для локального PR-профиля и штатного `CI` используй общие canonical selector, команды и suites проекта на сопоставимом кандидате. Различия среды и стадии CI-only фиксируй в Validation Plan.

| Что изменилось | Что проверять |
| --- | --- |
| Только документы, включая эталоны | Полный diff подтверждает отсутствие влияния на runtime, сборку и входы выпуска. Проверь документы, ссылки и затронутые контракты, сохрани итоговый required gate. При влиянии на launcher, генерацию или выпуск проверь потребителей. |
| Известное влияние на код или поведение | Базовый PR-профиль и проверки затронутых компонентов и зависимостей. Учитывай AC, критичное общее ядро и риски доступа, денег, миграций и целостности данных. |
| Общие входы, ошибка selector, неполный diff или неизвестное влияние | Расширь выборку до достаточного охвата и запиши причину. Учти config/lockfiles, миграции, test infrastructure и динамические связи. Неизвестный или необъяснимо пустой результат оставь открытым. |

В обычном PR-профиле используй применимые static/build, unit, component, API, DB, integration и browser проверки. Дорогой широкий `affected` запускай отдельно в доступной допущенной среде по конкретному риску или поручению. Если он нужен для приёмки, включи в Validation Plan до push. Для включения дорогого профиля в обычный CI нужны обоснование и отдельное согласование.

Определи selection до тяжёлого setup. Поднимай БД, браузеры и другие сервисы только для jobs, которым они нужны. Запускай итоговый required gate и при сбое или отмене зависимых jobs. Учитывай итоги всех применимых jobs и основания skips. Required workflow не должен оставлять статус Pending из-за фильтров ветки, пути или сообщения commit. N/A требует подтверждённой неприменимости, reuse по §3 записывай отдельно. Ошибка selector, недоступность зависимости и незавершённый required job не дают PASS.

Для проектов с CI защити основную ветку от прямого push, force-push и удаления. Требуй PR/MR и обязательный CI на актуальной ревизии (PR head, test merge commit или merge group). Сверь источник check с protections/rulesets. Ограничения платформы и согласованные исключения фиксируй. Для GitHub merge queue используй `merge_group`. Failed required command должна завершаться ошибкой, test discovery — находить ожидаемые tests. Запрещено скрывать обязательные сбои через `continue-on-error`, silent fallback или безусловный success. Self-review не заменяет required approval.

Используй существующие tests. Добавляй проверки существенных непокрытых AC, рисков или регрессий на подходящем уровне. Сохраняй обязательные assertions, browser gates и согласованные исключения. Coverage, mock и configuration сами по себе не доказывают поведение. Для существенного риска учитывай реальный entrypoint, execution model, данные и окружение.

## 3. Время CI и GitHub Actions minutes

Избегай дублей одной suite на `push` и `pull_request`. Отменяй устаревший CI того же PR/workflow через `concurrency` или эквивалент, сохраняя независимые и stateful jobs. Для длительных jobs задавай явные таймауты по фактической длительности и поведению зависаний. Используй безопасные caches по §4. Проверяй частые и дешёвые причины отказа до дорогих шагов, если это выгодно по истории. Не дроби быстрые команды и не сериализуй независимые jobs без пользы. Различай flaky, сбой среды и регрессию. Исправляй причину с сохранением assertions и gates.

**PR → main reuse.** Применяй, если проекту нужно подтверждение на `main` и reuse устраняет подтверждённый повтор. Автоматически подтверди связь слитого PR, проверенных head/base/tested revision и текущего `main`, совпадение Git tree и всех влияющих inputs (dependencies, test/workflow/config и environment). Учти merge commit, squash/rebase или merge queue. Используй trusted repository/workflow и успех всех required jobs последнего релевантного run/attempt этой PR revision. Более новый failed, cancelled, незавершённый или неизвестный результат блокирует reuse. При отличиях, недоступных records или неподтверждённых inputs выполни необходимые проверки `main`. Запиши основание и source run ID. Reuse не заменяет проверку нового артефакта и применимый CD.

Сравнивай сопоставимые runs по времени ожидания, суммарному времени jobs и подтверждённому billing раздельно. Учитывай selection/fallback, setup, tests, build и CD. Бюджет и целевую длительность устанавливай по истории проекта. Стоимость не ослабляет gates. Спекулятивные reruns и длительное наблюдение на GitHub-hosted Actions требуют отдельного согласования и проверки остатка лимита. Ограниченные post-checks и обоснованный retry transient ошибки входят в согласованный scope. Самоизменение workflow или auto-fix push требует отдельной узкой automation с trusted trigger, минимальными правами и защитой от циклов.

### Дополнительные проверки по риску

Специализированные load/stress/soak, large-data, fault и backup/restore выполняй в изоляции по риску и согласованному scope. Для дорогой кампании установи лимиты, критерий остановки и Evidence для воспроизведения сбоя. Playwright добавляй при доказуемой пользе сверх unit/component/API. Штатный режим headless, без debug/watch и автоматического открытия отчёта. Визуальная проверка и воспроизводимые assertions подтверждают разные гарантии.

## 4. Trust boundaries и supply chain

По умолчанию `permissions` read-only/none. Повышай только для нужной job/target. Используй ограниченные short-lived credentials/OIDC, когда это доступно. Передавай reusable workflows только нужные inputs/secrets. Untrusted PR/fork code не получает production secrets, write token, привилегированный persistent runner или внутренние ресурсы. Отделяй deploy runners от PR execution, учитывай изоляцию и очистку self-hosted runners.

`pull_request_target` и привилегированный `workflow_run` не исполняют untrusted PR code и не принимают его artifacts без проверки. PR metadata обрабатывай как данные. Проверяй формат и передавай значения через аргументы или environment вместо вставки в shell source. Фиксируй сторонние Actions и reusable workflows полным commit SHA из проверенного репозитория. Проверяй источники зависимостей, lock integrity и полномочия. Scans, SBOM, signing и attestations — по требованиям и риску.

Изолируй cache по trust context, ОС, runtime и lockfile. Привилегированная job не потребляет cache, доступный на запись недоверенной job. Cache не подтверждает provenance или право на reuse. Не помещай secrets в repository, artifacts, cache и logs.

## 5. Build и identity поставки

Связывай source revision, build run и неизменяемый digest или версию артефакта. При передаче между workflows сверяй repository, происхождение и identity. Production artifact проходит required validation в доверенном контуре. Успех untrusted PR сам по себе не делает его артефакт доверенным. При release build после merge свяжи артефакт с точным merge SHA и применимой validation. По возможности продвигай тот же артефакт. При пересборке проверь новый артефакт и воспроизводимость inputs. CD не зависит от удаляемой feature/fix branch. Публикация — этап согласованной поставки.

### Версии и release notes

Следуй принятой схеме проекта. Свяжи версию с точным SHA/артефактом и сохраняй привязку опубликованного тега. При ведении releases оформляй значимые изменения после applicable delivery Goal, для отдельно поставленного исправления назначь новую версию. Краткие notes составляй по подтверждённому diff между версиями, включая несовместимость и действия при обновлении. Ретроспективные записи — по поручению, с пометкой о восстановлении по истории. Учитывай tag/release triggers, избегай отдельного PR и повторного CI/build/CD ради notes. Release не подтверждает READY или поставку.

## 6. CD и recovery

До изменения среды проверь trusted trigger, repository/ref, exact revision/artifact, target, service, config, полномочия, protections и preconditions. Сериализуй поставки в один target. Непосредственно перед применением проверь, что отложенная job не затрёт более новую версию. Отмена начатой миграции или поставки допустима, если она сохраняет согласованность состояния. Retry требует известной idempotency или безопасной точки продолжения.

Успех поставки подтверждают работающая версия, readiness и прикладной smoke по проекту. Failed post-check останавливает продвижение. Зафиксируй результат, владельца реакции и согласованное действие восстановления. Для managed платформ проверь account/project, service, bindings и фактическую маршрутизацию. При поэтапной поставке используй предусмотренные сигналы и критерии продолжения, паузы и восстановления. При canary сравни candidate и контроль на сопоставимом трафике в согласованном окне.

### VPS, Docker Compose и IaC по применимости

Проверь SSH host identity, deploy directory, remote/ref/revision, Compose project, допустимые services и persistent volumes. Сохраняй host verification. Git-based deploy использует fast-forward либо exact revision в чистой release directory с сохранением неизвестных изменений. Разделяй доступ CI к VPS и чтение repository/artifact с VPS. Штатная поставка сохраняет volumes и исключает принудительный reset, широкую очистку и system-wide prune. Первичная настройка хоста и перенос данных требуют своего scope.

Для IaC подтверди account/workspace, plan diff, revision, права и влияние на persistent resources. Используй state locking и проектную recovery procedure. Защити state и plan artifacts. Пересоздание или удаление ресурса требует отдельного допуска.

## 7. Runtime configuration и stateful changes

Установи владельца runtime config и secrets. CD сохраняет существующие значения, включая production `.env`. Schema и examples содержат безопасные значения. Отсутствующее обязательное значение блокирует deploy. Проверяй config без раскрытия секретов. Rotation и recovery выполняй в разрешённом scope.

Классифицируй изменения БД, очередей, файловых хранилищ и volumes:
- `NONE` — persistent schema/data сохраняются.
- `BACKWARD_COMPATIBLE_AUTOMATED` — версионированная миграция совместима в окне rollout. Известны locking, длительность, поведение при failure/retry, необходимые backup/recovery preconditions и post-check.
- `EXPLICITLY_GATED` — destructive, несовместимое, необратимое или privileged изменение. До зависимого этапа нужны явные scope/authorization, target, preconditions, recovery/forward-fix и stop criteria. При обязательном backup подтверди пригодность восстановления по принятой процедуре.

Открытый stateful gate блокирует свой этап. Auto-rollback допустим при проверенной совместимости artifact/config с уже изменённой schema/state. Откат кода не восстанавливает данные. При отсутствии безопасного rollback применяй согласованный forward-fix или recovery gate. Restore, перенос данных, удаление volumes и широкую очистку выполняй только в разрешённом scope.

## 8. Records и проверка конфигурации

Храни первичные records с проверяемой revision: CI run/check ID и итоги required jobs, build run и identity артефакта, CD run/deployment ID, target, фактически запущенная версия, время, migration result и post-checks. Сохраняй selection/reuse/fallback reason и существенные timings в существующих records. Установи нужные retention/access, исключи secrets. Config подтверждает настройки, выполнение подтверждают records на нужных target и revision.

При настройке локально проверь затронутые trigger/revision/selection/reuse/trust/failure paths и required protections безопасным способом. Сверь неполный diff, changed inputs, отсутствие records и более новый failed run. Фиксируй ограничения. Production и destructive сценарии ради проверки конфигурации не запускай.

## 9. Проектная адаптация

Фиксируй в существующих README/runbook canonical команды и prerequisites preflight, обычного PR-профиля, полной регрессии, условия `main` validation/reuse и поставки. Укажи проектные отличия, основания и применимые среды. Для preflight и полной регрессии используй отдельные команды или режимы общего скрипта без CD. Отсутствующий профиль отмечай как gap. Для `Full regression` укажи назначенную ветку и запуск по явному запросу на конкретный прогон. Специализированные прогоны в расписании требуют отдельного поручения.

Для общих входов новых и обновляемых SSH-workflows используй по применимости `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY` и `DEPLOY_KNOWN_HOSTS`. В README/runbook фиксируй имя, назначение, область и job-потребителя каждого входа без значений. Имена окружений отражают реальные цели поставки (`production`, `staging` по применимости).

Сверяй соответствие по workflows/settings/scripts и первичным records. Эталон обновляй в ближайшем согласованном PR. Если правка только документов запускает лишнюю работу, совмести её с необходимым исправлением workflow. Готовый проверенный PR ради эталона не обновляй. Для сверки используй доступные records и локальные проверки. Отдельные Actions ради документа не запускай. Исключение из safety contract требует решения владельца с правилом, причиной, scope, риском, compensating checks и stop/recovery criteria.
