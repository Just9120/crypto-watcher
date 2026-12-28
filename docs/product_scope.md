# CryptoWatcher — Project Spec

Действующие требования и критерии приёмки CryptoWatcher. Общая навигация находится в [README](../README.md).

## Источник требований

**S19.** «Требования к проекту CryptoWatcher», Drive ID `1wNt8hpuZTrvMLmSbfTU5H4hQTzngNDQW3DG3Lm7APyE`, вкладка `t.0`, 142 параграфа, обновлено `2026-12-17T15:56:16.678Z`. Этот источник уточняет S17/S18. Сохраняются согласованные проектные инварианты и стабильные ID действующих AC.

Решение владельца по базовому профилю сохраняет широкий охват 5m/15m при любом watchlist. Граница отбора для outcome и порог ACK определены в AC-06-08 и AC-07-08. Эксплуатационные проверки описаны в [runbook](runbooks/bounded-storage-reset.md).

## Интерфейсы и инварианты

Identity: Exchange+Instrument+Market Type, Spot/Perpetual не смешиваются. Events/episodes/reference/settings/provenance versioned и immutable по методике; экспорт/consumer должны отличать поздние результаты от decision context. Owner settings/private и Telegram chat delivery не взаимозаменяемы. Изменение public commands/callbacks/export/agent contract проверяется как compatibility boundary.

Радар описывает рыночные события для ручного разбора. Обработка работает детерминированно на публичных рыночных данных. Ордеры, торговые полномочия, LLM, новости, макроданные, другие биржи и отдельный Web UI находятся вне текущего охвата. Активная поставка самостоятельного радара использует Telegram.
Исторический контракт транспорта описан в [runbook совместимости](runbooks/agent-delivery.md).

## Эпики и критерии приёмки

### E01 — Назначение, границы и владелец

Requirement REQ-E01; источник S19.

Личный deterministic Python radar Bybit без LLM/news/trading credentials, ордеров, risk management и Web SPA. Trading Agent — самостоятельный advisory consumer, execution authority остаётся вне CryptoWatcher.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-01-01 — Детерминированный Python runtime | При одинаковых market data и settings повторный расчёт даёт одинаковые metrics без LLM. Проверка: fixtures и анализ imports/вызовов. |
| AC-01-02 — Нет торговых полномочий | Radar/manual сценарий работает без trading credentials; код и structured context не создают BUY/SELL, position size, order type и ордера. Проверка: анализ endpoints и contract tests на запрещённые поля. |
| AC-01-03 — Bybit-only ingestion | Все активные market-data пути используют Bybit; новости, macro и другие биржи не подключаются. Проверка: inventory источников, handlers и сетевых adapters. |
| AC-01-04 — Доступ только владельцу | Чужой Telegram user/chat и пустая/невалидная owner configuration не получают domain state и не меняют его; каждый command/callback соблюдает один access policy. Проверка: positive/negative tests, в том числе /terms и group chat. |
| AC-01-05 — Отдельный сервис без собственного Web UI | CryptoWatcher имеет отдельные repository/runtime, полезен без trading agent и не требует SPA/PWA. Проверка: entrypoint/dependency inventory и offline domain сценарий. |

### E02 — Universe и watchlist

Requirement REQ-E02; источник S19.

Широкие динамические Spot USDT и USDT Perpetual universe раздельны. Metadata/pagination/eligibility fail closed для неизвестных специальных типов; USDT сам по себе не делает xStocks/TradFi/RWA/Event Contracts допустимыми. Liquidity настраивается; Watchlist до десяти токенов по Bybit base asset. Оба рынка токена занимают одно место. Ручные закрепления учитываются в лимите и сохраняют независимые настройки. Свободные места заполняются ликвидными парами со свежими закрытыми 5m/15m сигналами. Кандидаты ранжируются по силе движения цены и относительному всплеску оборота по каждой паре. Автоматически добавленный токен освобождает место после потери актуальности сигнала.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-02-01 — Два широких universe | После refresh доступны все подходящие Spot USDT и USDT Perpetual, без fixed Top 100; данные и events двух рынков не смешиваются. Проверка: paginated metadata fixtures, >100 instruments, одинаковый symbol в обоих рынках. |
| AC-02-02 — Eligibility инструментов | Не-USDT, non-Trading, запрещённые и неизвестные специальные типы исключены; eligibility основана на metadata, а не суффиксе symbol. Проверка: positive/negative fixtures и pagination. |
| AC-02-03 — Настраиваемая liquidity | Изменение минимальной liquidity меняет eligibility universe; liquidity не навязана формуле каждого detector. Проверка: boundary values, refresh и фактические active settings. |
| AC-02-04 — Watchlist по рынкам | До 10 токенов, два рынка токена занимают одно место. Владелец закрепляет отдельные пары, их настройки и порядок сохраняются после restart. Ручные закрепления получают места первыми и сохраняются при автоотборе. Свободные слоты заполняются свежими ликвидными парами по движению цены и относительному всплеску оборота. Потеря актуальности освобождает автоматическое место. Проверка включает два рынка одного токена, ручные закрепления, ранжирование, освобождение места, restart и совместимость ранее сохранённого списка. |

### E03 — Realtime ingestion и timeframes

Requirement REQ-E03; источник S19.

Базовые 5m/15m и выбранные 1m/3m работают одновременно на закрытых свечах. WebSocket приоритетен, REST — bootstrap/recovery/outcome. Gaps и неполнота ограничивают расчёт, backfill не создаёт исторические live alerts. Контекст 30m/1h опционален.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-03-01 — WebSocket обоих рынков | Runtime подписывается на public streams обоих рынков, выполняет REST bootstrap и восстанавливает subscriptions после disconnect/restart. Проверка: adapter tests с reconnect и безопасный live smoke. |
| AC-03-02 — Одновременные timeframes | Для обоих рынков базовый профиль обрабатывает весь подходящий universe на 5m/15m, быстрый 1m/3m покрывает основные монеты, ручную и автоматическую части watchlist и ограниченный автоотбор для сопровождения эпизодов. Переполнение явно видно, ротация сохраняет базовые потоки и незавершённые обязательства. Объединение сохраняет исходные TF. Проверка: scope, subscribe/recovery, ротация и event provenance. |
| AC-03-03 — Закрытые свечи | Незакрытая candle не участвует в подтверждённом kline event; на границе закрытия eligible только closed candle. Проверка: open/closed/boundary fixtures. |
| AC-03-04 — Gaps и recovery | Потеря/неполнота данных ограничивает detectors/outcomes; recovery восстанавливает историю без исторических live alerts и помечает неполные horizons. Проверка: gaps, duplicate/out-of-order/reconnect replay. |
| AC-03-05 — Разделение cadence и TF | Изменение частоты получения данных не меняет размер свечи и наоборот; UI и расчёт используют разные параметры. Проверка: settings/domain fixtures. |

### E04 — Detectors и metrics

Requirement REQ-E04; источник S19.

Поддерживаются price impulse, turnover spike, range breakout, volatility expansion и composite. Формулы/units/provenance детерминированы; liquidity прежде всего eligibility. Активность domain detector отличается от выбора Telegram families; disabled detector не создаёт историю/расчёты. Автоматической production calibration нет.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-04-01 — Composite formula | Для полных закрытых свечей composite использует abs(close/prev_close−1) ×100, turnover/latest против среднего предыдущих candles и active thresholds; equality проходит, любой failed filter запрещает signal. Проверка: deterministic boundary/zero-history fixtures. |
| AC-04-02 — Набор detectors на двух рынках | Price impulse, volume/turnover spike, range breakout, volatility expansion и composite impulse дают воспроизводимые events отдельно для Spot/Perpetual. Проверка: positive/negative/boundary fixtures утверждённых формул и versions. |
| AC-04-03 — Provenance и direction | Каждый event сохраняет detector/version, settings snapshot, исходные данные, metrics/units и обоснованный direction/strength. Проверка: schema и replay fixtures, neutral case. |
| AC-04-04 — Изоляция ошибок | Ошибка одного detector или optional context видна в diagnostics и не останавливает исправные detectors/рынки. Проверка: fault injection и наблюдаемые degraded flags. |
| AC-04-05 — Без auto calibration | Analytics или outcome не меняют production thresholds автоматически; изменяет только явная owner операция. Проверка: анализ всех settings writers и negative test при ingestion/outcome. |
| AC-04-06 — Активация detector отдельно от уведомлений | Owner включает detectors независимо от Telegram families; отключённый detector не создаёт history, episodes и расчёты, активный продолжает работу при mute. Проверка: persisted selection, live apply/CAS, positive/negative admission и два независимых consumer. |

### E05 — Episodes и freshness

Requirement REQ-E05; источник S19.

Единица продолжающегося движения — episode. Сохраняются начало, новое detector/TF подтверждение, существенное усиление и завершение; однотипные свечные повторы не отдельная история/исследование. Max lifetime/re-arm, market/detection/receipt timestamps и fresh/stale/expired обязательны.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-05-01 — Episode aggregation | Связанные events формируют episode с началом, обновлением, strength и исходными TF/detectors; Spot/Perpetual раздельны. Проверка: interleaved event fixtures и history readback. |
| AC-05-02 — Значимые обновления episode | В одном движении сохраняются начало, новое подтверждение detector/TF, существенное усиление и завершение. Однотипная свеча не создаёт отдельную историю/исследование. Значимые глобальные сигналы и обновления доступны для Telegram по настройкам независимо от состояния пула. Проверка: последовательные свечи, новые TF/family, усиление, closure/restart. |
| AC-05-03 — Завершение и re-arm | Episode закрывается по согласованным условиям или max lifetime, новое независимое движение создаёт новый episode; restart сохраняет незавершённое. Проверка: time-controlled lifecycle/restart tests. |
| AC-05-04 — Freshness и timestamps | Market/detected/received timestamps не взаимозаменяются; fresh/stale/expired зависят от event type/TF. Expired не выдаётся за новый fresh в Telegram/consumer. Проверка: clock-controlled expiry/replay tests. |

### E06 — History и outcome analytics

Requirement REQ-E06; источник S19.

Для episode один набор 5/15/30/60min outcomes и MFE/MAE от первого immutable observation/reference. Описательная статистика считает уникальные episodes с явными groups/completeness, не вклад каждого detector и не доходность стратегии. Постоянного N20/control-period research в рабочем цикле нет. Export/causal context не подменяет старые решения поздними данными.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-06-01 — История значимых episodes | Значимые события и revisions episode сохраняют ID, instrument/market, detector/version/settings, direction/TF, metrics/timestamps/context независимо от Telegram. Повторные свечные подтверждения не становятся отдельными исследованиями. Проверка: replay/transaction/restart/readback и неизменный episode ID. |
| AC-06-02 — Один набор outcome от начала episode | Для отобранного в пул episode один раз создаются горизонты 5/15/30/60 минут от первого наблюдения и immutable reference time/price; новые подтверждения, задержка расчёта и Telegram не меняют точку отсчёта. Owner horizons совместимы с 72 часами. Проверка: много подтверждений, поздний worker, restart, точные границы и уникальность jobs/results. |
| AC-06-03 — Returns и развитие | Outcome показывает price return, движение в сторону/против direction, continuation/reversal; neutral events используют ненаправленные metrics. Неполные данные помечены. Проверка: directed/neutral/gapped series. |
| AC-06-04 — MFE/MAE | MFE/MAE воспроизводимо вычисляются для сопровождаемых episodes на горизонтах 5/15/30/60 минут. Вне пула сохраняется глобальная история, обязательные outcome/MFE/MAE отсутствуют. Проверка: known OHLC/time series и gaps. |
| AC-06-05 — Описательная статистика уникальных episodes | N считает уникальные episodes. Статистика раздельно показывает общую совокупность и выборку подробного сопровождения с её outcomes и полнотой. Отсутствие расчёта не считается нулём. Видны последующее движение, continuation/reversal и полнота по versions/settings/markets/TF с явно определённой группировкой; нет постоянных N20/control-period исследований или заявления прибыльности и отдельного вклада каждого detector. Проверка: controlled multi-confirmation cohorts до/после expiry. |
| AC-06-06 — Export и неизменность | Export выбранного периода/detector/version/market содержит глобальную историю, статус отбора, фактическое покрытие и outcomes сопровождавшейся выборки для coding agent; старые результаты/settings не пересчитываются незаметно. Для подробностей период точный. После их истечения архивный диапазон нормализуется до UTC-дней. CSV, NDJSON и аналитика показывают запрошенные и фактические границы, охват и ограничения. Проверка: filters/pagination/versioned export readback до и после expiry, включая границы внутри дня. |
| AC-06-07 — Нет future leakage | Исторический decision context содержит только данные, доступные на момент события; поздние outcomes/max episode strength доступны analytics отдельно. Проверка: time-travel/revision fixtures. |
| AC-06-08 — Автоматический отбор для подробного сопровождения | Автоматический ограниченный пул принимает эпизоды для полного outcome/MFE/MAE и дополнительного контекста, сохраняет причину и время отбора. Ручные закрепления дополняют отбор эпизодов. Состав пула не меняет watchlist и настройки. Outcome готов в течение 60 секунд с более позднего из двух моментов — закрытия исходного горизонта или фактического отбора в пул. Возраст от исходного горизонта сохраняется в диагностике. Проверка: выбор, отсутствие места, поздний отбор, перезапуск, граница 60 с и ручное закрепление. |
| AC-06-09 — Ограничение обязательств при ротации пула | Прогрев, ручные закрепления, активные episodes и незавершённые расчёты входят в бюджет. Ротация не прекращает обязательства принятого episode и не создаёт неограниченный хвост; глобальное обнаружение и штатная доставка Telegram сохраняются при заполнении пула. Проверка: предельная ёмкость, ротация, recovery и обязательства после замены. |

### E07 — Telegram alerts, control deck и manual use

Requirement REQ-E07; источник S19.

Telegram функционально обеспечивает alerts, status/settings/watchlist/mutes, history/outcome/analytics/digest/download/help/diagnostics без обязательного запоминания slash-команд. Старые команды/callbacks — проверяемый compatibility contract. Mute и настройки доставки независимы от domain detection.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-07-01 — Полный realtime alert | При meaningful live event владелец видит compact instrument/market/type/TF/direction/metrics/strength/freshness; optional context помечен. Уточнение владельца 24Oct: ключевые значения движения, пробоя, отношений и интенсивности выделяются жирным; исходные числа/единицы и сохранённый текст повторной отправки не меняются. Проверка: render fixtures, UTF16 entity bounds/length/parse tests и owner Bot API smoke. |
| AC-07-02 — Ссылка на правильный рынок | Spot и Perpetual alerts открывают соответствующий Instrument/Market Type Bybit; открытие ссылки не создаёт ордер. Проверка: URL mapping fixtures и безопасный browser/manual smoke. |
| AC-07-03 — Control deck | Владелец открывает status/settings/list/add/remove/mute/terms через Telegram controls без запоминания команд; no-op settings не вызывает noisy error. Проверка: keyboard/handler fixtures и no-op exception scenario. |
| AC-07-04 — Правдивый active status | Status/settings различают возможности, активные detectors и уведомления, показывают реальные рынки/universe/TF/thresholds и состояние данных. Старое решение не применяется после concurrent revision. Проверка: persisted/readback, отключённый detector, settings race. В watchlist видны число занятых мест и автоматически добавленные токены. |
| AC-07-05 — Управление доставкой | Realtime alerts включаются/выключаются отдельно от digest; mute действует на Telegram delivery, история продолжает накапливаться. Проверка: раздельные настройки, mute и изоляция ошибок Telegram от истории. |
| AC-07-06 — Просмотр episode outcome | По episode доступны глобальные сигналы и статус сопровождения. Для выбранного episode outcome использует первую зафиксированную цену и время. Неотбор, неполные данные и истечение срока подробностей различимы. Проверка: несколько confirmations→один результат, navigation/expiry; без торговой рекомендации. |
| AC-07-07 — Объяснение manual | Для каждого detector доступно почему он сработал и значения metrics/terms; manual use не требует account credentials или trading agent. Проверка: detector explanation fixtures и disconnected consumer сценарий. |
| AC-07-08 — Срок подтверждения Telegram | Алерт по ручной или автоматически добавленной паре из watchlist либо значимое обновление уже сопровождаемого эпизода получает ACK Telegram в пределах 60 с от закрытия свечи, вызвавшей алерт. Действуют mute, настройки чувствительности и freshness. Первые сигналы вне watchlist идут в общем потоке в пределах freshness события. Проверка: обе волны с приоритетными свечами в хвосте, точный close/ACK, отсутствие потерь и накопления обычной очереди. |
| AC-07-09 — Наблюдение и рыночный сценарий | Алерт различает необычное движение цены/оборота и подтверждённое условие сценария лонга либо шорта. Сценарий показывает выполненное условие и уровень или движение для отмены. Проверка: обычное наблюдение, подтверждение и отмена обоих направлений, формат сообщения и повторная доставка. |

### E08 — Owner settings и presets

Requirement REQ-E08; источник S19.

Owner domain settings persistent и отделены от secrets/infra (.env) и chat delivery. Markets/universe/active detectors/thresholds/liquidity/TF/enrichment/watchlist/policy/horizons управляются без обычного restart, с validation/CAS и profiles/manual override. Lookback/horizons укладываются в 72h.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-08-01 — Owner configuration | Persisted owner configuration содержит markets/universe, активные detectors, thresholds/liquidity/TF, enrichment/watchlist и policy/horizons; delivery families/chat ID отделены. Проверка: roundtrip, отдельное включение detection/delivery, приватные настройки при reset/restart. |
| AC-08-02 — Изменение без restart | Owner меняет обычные settings, validated revision применяется в runtime без .env editing/restart; invalid/NaN/negative значения не ломают state. Проверка: concurrent update и validation tests. |
| AC-08-03 — Profiles и manual parameters | Несколько готовых sensitivity profiles показывают изменяемые thresholds; owner может отдельно настроить параметры и увидеть фактические активные значения. Проверка: apply/edit/reset profile fixtures. |
| AC-08-04 — Настройки совместимы с 72 часами | Lookback и outcome horizons укладываются в 72 часа; несовместимые значения отклоняются с объяснением без изменения revision/state. Параметры detector windows валидируются во всех путях ввода и миграции. Проверка: 72h boundary, >72h, NaN/negative/oversized и прежние настройки. |
| AC-08-05 — Индивидуальный профиль основных монет | Для выбранных основных инструментов владелец задаёт TF в пределах профиля и чувствительность по цене и обороту. В Telegram видны эффективные настройки. Они сохраняются при restart и не переписываются автоотбором. Проверка: два инструмента и два рынка, применение, сохранение, несовместимые значения и переключение подписок. |

### E10 — Persistence, migration и recoverability

Requirement REQ-E10; источник S19.

Owner/private/chat/runtime/history schemas разграничены. Corrupt/unknown state fail closed, private migration/restart/backups проверяются. Плановая retention допустима; неизвестные/чужие данные не перезаписываются и не удаляются.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-10-01 — Разделение хранения | Owner settings, delivery chat state, runtime и history имеют явное владение и совместимые persistent schemas. Проверка: schema/persistence roundtrip и ownership tests. |
| AC-10-02 — Расширяемая история | Новый detector/version/context добавляется без destructive migration старых events/outcomes; previous revisions доступны в пределах срока хранения. Обычный deploy, restart и изменение пула сохраняют действующую валидную историю, owner settings, watchlist, credentials, private state и инфраструктурную конфигурацию. Рыночная история показывает начало и фактическое покрытие накопления. Плановая retention действует при обновлении. Проверка: upgrade/compatibility и retention fixtures. |
| AC-10-03 — Безопасная миграция/recovery | Legacy custom/seed/mutes/overrides сохраняются при согласованной owner migration; corrupt/unknown-version state не перезаписывается, backup/restore проверяемы. Копии БД и временные файлы удаляются после проверки принадлежности CryptoWatcher и отсутствия зависимости восстановления или текущей работы. Проверка: old payloads, empty list, corruption/forward-version и restore tests. |
| AC-10-04 — Restart continuity | Restart восстанавливает settings/watchlist, episodes, subscriptions и delivery/outcome pending work без ручного production state edit. Проверка: crash/restart/duplicate-replay integration tests. |

### E11 — Digest и derivatives context

Requirement REQ-E11; источник S19.

Digest строится из общей episode history, считает уникальные значимые episodes/активность, strongest/ongoing и detectors обоих рынков; interval/toggle независимы от realtime. Optional Spot derivatives OI/changeOI/funding/basis имеют надёжный asset mapping/provenance и не блокируют core radar.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-11-01 — Digest уникальных episodes | Digest общей истории за период показывает число значимых уникальных episodes, наиболее активные инструменты, сильные/продолжающиеся движения и detectors обоих рынков. Повторные свечные подтверждения не увеличивают независимый N. Проверка: fixed-period dataset с несколькими confirmations в одном episode. |
| AC-11-02 — Digest schedule/toggles | Owner меняет interval и включает digest независимо от realtime; restart сохраняет настройки и не дублирует один digest interval. Проверка: controlled scheduler/restart tests. |
| AC-11-03 — Безопасный derivatives enrichment | У отобранного в пул Spot episode надёжно сопоставленный Asset получает доступные OI/change OI/funding/basis; отсутствие perpetual/metric не блокирует Spot. Проверка: mapping/optional failure fixtures. |
| AC-11-04 — Provenance enrichment | Каждый derivatives показатель имеет source/market/units/timestamps, собственный cadence; enrichment не заменяет самостоятельный Perpetual detector. Проверка: schema/freshness и separate market events. |

### E12 — Технические границы, CI/CD и эксплуатация

Requirement REQ-E12; источник S19.

Python/SQLite — исходная основа, логические границы ingestion/domain/persistence/analytics/delivery обязательны; один/два writer или структура модулей новыми требованиями не фиксированы. Docker/GitHub Actions/известный VPS, source/artifact/recovery gates, secrets и воспроизводимая проверка по [CI/CD Rules](../ci-cd-rules.md) и [процедуре поставки](runbooks/delivery.md). Health/liveness не равно timely data/24h acceptance.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-12-01 — Docker/VPS runtime | Собираемый Docker artifact запускает сервис с persistent data volume/config; после restart данные сохраняются. Проверка: target-runtime image build/start/restart и readback без production mutation. |
| AC-12-02 — GitHub Actions delivery | Изменения проверяются Actions перед обновлением приложения; CI→merge→CD доставляет идентифицируемый artifact/revision на известный VPS с required gates/post-checks. Проверка: первичные CI/CD records и live version/smoke. |
| AC-12-03 — Domain boundaries и diagnostics | Ingestion/domain/persistence/analytics/delivery логически разделены; diagnostics показывает streams/markets/detectors/universe/gaps/recovery и доставку Telegram, отличая отсутствие events от отсутствия данных. Проверка: architecture review и degraded-state tests. |
| AC-12-04 — Secrets и проверяемые изменения | Secrets не попадают в tracked artifacts, alerts/logs/context; критичные auth/migration/data paths имеют воспроизводимые regression checks и dependency/config review. Проверка: negative leakage fixtures, regression suite и security inventory. |
| AC-12-05 — Полный профиль проверки без deployment | Существует canonical полный поддерживаемый применимый профиль для exact main SHA без запуска CD, с inventory/prerequisites и итогами suites/skips, включая Linux/native/recovery и применимые image/qualification gates. Его запуск — отдельное поручение, не обязательная часть каждого аудита. Проверка: scripts/README/workflow review и первичные records при отдельном запуске. |

### E13 — Компактное хранение, сроки и новый период истории

Requirement REQ-E13; источник S19.

Details значимых episodes/updates/outcomes30d; general candles72h, дальше только использованные inputs доступных details. Описательные агрегаты 12 месяцев без всех raw arrays; отдельного 90–180d context archive нет. Queues/leases имеют finite wait и terminal result. Working DB/index/freepages/WAL/SHM/journal≤35,000,000,000B — потолок; backup/temp/physical reserve отдельно. Экономия не ухудшает общий VPS.

| AC | Критерий и способ проверки |
| --- | --- |
| AC-13-01 — Общие данные без полных дублей | При повторной обработке и пересекающихся source windows актуальные heads ссылаются на immutable revisions; общие candles/settings/context не копируются полностью в каждый event/outcome. Формулы, результаты, provenance, все events/markets/detectors/TF сохраняются. Проверка: equality с исходными аналитическими fixtures, replay/restart и измерение bytes/event с outcomes/services. |
| AC-13-02 — Bounded retention и рабочее окно | Подробности значимых episodes/updates/outcomes30d, общие свечи — скользящие 72h. Дольше остаются только действительно использованные inputs доступных подробностей; автоматическая bounded cleanup сначала сохраняет агрегаты, затем освобождает зависимости. Проверка: controlled-clock 72h/30d, перекрывающиеся ссылки, restart, jobs и GC без полного архива рынка. |
| AC-13-03 — Описательные агрегаты 12 месяцев | 12 календарных месяцев сохраняются описательные результаты по уникальным episodes с N/completeness/methodology/version/settings/market/TF и охватом отбора. Outcome-агрегаты относятся к сопровождавшейся выборке. Старые подробности и все исходные массивы не обязательны; ограничения UTC-day granularity/периода одинаковы в export и Telegram. Никакого скрытого пересчёта по новым settings. Проверка: cohorts/expiry/period/export с multi-confirmation episodes. |
| AC-13-04 — Только использованный context | Отдельный 90–180d архив укрупнённого market context не нужен. Фактически использованный context сохраняет provenance в пределах 30d details, далее доступны описательные агрегаты без всех исходных массивов. Optional30m/1h context не превращается в обязательный источник/alert. Проверка: input ownership, TTL/GC и отсутствие неиспользуемого общего архива. |
| AC-13-05 — Конечные служебные зависимости | Completed jobs/queues сокращаются до необходимого состояния; retry/restart/dedup сохранены. Pending расчет/доставка при истечении допустимого ожидания получает явный terminal status и освобождает зависимости; service cursors не удерживают архив бессрочно. Проверка: fault/retry/restart/expiry и replay fixtures. |
| AC-13-06 — Рабочий набор≤35GB и устойчивость общего VPS | Diagnostics bounded показывает категории/indexes/journals, net growth и единую объяснимую оценку фактически включённых механизмов. Рабочий набор до 35 000 000 000 байт включает файл БД с данными, индексами, свободными и прочими страницами, а также отдельные WAL, SHM и rollback journal. Раздельно учитываются логи приложения, копии данных и настроек, файлы поставки, временные файлы и эксперименты. Физические итоги и резерв соседей сверяются по каждому тому без двойного учёта. Пиковое место учитывает одновременные копии, staging и файлы при обслуживании, поставке, откате и восстановлении. Экономия не создаёт растущие просроченные расчёты, stale market data/Telegram и ущерб соседям. Проверка: воспроизводимый полный путь и CPU/RAM/I/O/peak-space, затем 30min/24h на неизменной версии/settings; future horizons не backlog. |
