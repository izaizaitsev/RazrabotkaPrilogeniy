# Async Jobs — FastAPI + RabbitMQ

## ДЗ-10: запуск и проверка

В каталоге `jobs10` выполните `docker compose up --build`. Swagger: http://localhost:8000/docs; RabbitMQ Management: http://localhost:15672.

```bash
curl -i -X POST http://localhost:8000/jobs -H 'Content-Type: application/json' -d '{"text":"Hello RabbitMQ"}'
```

Ответ: HTTP 202 и идентификатор задачи со статусом `ACCEPTED`. Подставьте идентификатор в `curl http://localhost:8000/jobs/<UUID>` (без угловых скобок). После обработки ожидается `DONE`, результат — 2 слова и 14 символов. Неизвестный ID возвращает 404, пустой текст — 422, неподтверждённая публикация в текущей реализации — 503.

Service A (FastAPI) принимает текст, Service B (worker) подсчитывает слова и символы. Очередь `tasks` передаёт `id` и `text`, очередь `results` — событие `JobCompleted` с результатом и временем завершения. Обе очереди durable. Текущее состояние хранится в памяти процессов.


### 1. Сага с компенсациями

Сценарий: принять текст, зарегистрировать обработку, вычислить и сохранить статистику, предоставить результат клиенту.

| Шаг | Локальная транзакция | Событие-факт | Компенсация | Видимое промежуточное состояние |
|---|---|---|---|---|
| 1. A: принять задачу | Создать jobs и запись outbox | JobCreated | Пометить задачу FAILED, сохранить причину | ACCEPTED (A) |
| 2. B: зарегистрировать обработку | Создать work с уникальным job_id и запись outbox | JobStarted | Отменить work, освободить ресурсы | PROCESSING (B и затем A) |
| 3. B: сохранить статистику | Записать результат, изменить work и добавить outbox | JobCompleted | Аннулировать результат и пометить work CANCELLED | RESULT_READY (B) |
| 4. A: завершить задачу | Сохранить результат в jobs, записать outbox | JobFinalized | При отдельном согласованном отзыве скрыть результат и перевести задачу в COMPENSATING | DONE (A) |

При неисправимой ошибке до завершения B отменяет уже выполненные локальные шаги в обратном порядке и публикует JobFailed только после завершения компенсаций. A получает JobFailed и фиксирует FAILED. При неисправимой ошибке финализации A переводит задачу в COMPENSATING и публикует JobFinalizationFailed; B аннулирует результат и отменяет work, затем публикует JobFailed. Временные сбои приводят к повтору, а не к компенсации. Успешный DONE завершает сагу; отдельный отзыв результата после DONE не входит в обычный сценарий, но его компенсация указана в таблице. Компенсации идемпотентны и сохраняют историю. При сбое компенсации она повторяется, задача остаётся COMPENSATING до подтверждения. GET показывает состояние A; RESULT_READY — локальное состояние B, не обещание клиенту.

### 2. Хореография

Выбрана хореография, поскольку бизнес-участников всего два. Сервисы реагируют на события через RabbitMQ без отдельного оркестратора. Ветвления ограничены успехом и ошибкой обработки или финализации. При росте числа участников и усложнении компенсаций можно рассмотреть оркестрацию.

```mermaid
sequenceDiagram
    participant U as Клиент
    participant A as Service A
    participant Q as RabbitMQ
    participant B as Service B
    U->>A: POST /jobs
    Note over A: TX: jobs ACCEPTED + outbox JobCreated
    A-->>U: 202 Accepted
    A->>Q: Relay: JobCreated
    Q->>B: tasks
    Note over B: TX: work PROCESSING + outbox JobStarted
    B->>Q: Relay: JobStarted
    Q->>A: results: JobStarted
    alt Обработка успешна
        Note over B: TX: результат + outbox JobCompleted
        B->>Q: Relay: JobCompleted
        Q->>A: results: JobCompleted
        alt Финализация успешна
            Note over A: TX: DONE + outbox JobFinalized
            A->>Q: Relay: JobFinalized
        else Неисправимая ошибка финализации
            Note over A: TX: COMPENSATING + outbox JobFinalizationFailed
            A->>Q: Relay: JobFinalizationFailed
            Q->>B: tasks: JobFinalizationFailed
            Note over B: TX: аннулирование результата и отмена work + outbox JobFailed
            B->>Q: Relay: JobFailed
            Q->>A: results: JobFailed
            Note over A: TX: FAILED
        end
    else Неисправимая ошибка обработки
        Note over B: TX: отмена work + outbox JobFailed
        B->>Q: Relay: JobFailed
        Q->>A: results: JobFailed
        Note over A: TX: FAILED
    end
    U->>A: GET /jobs/id
    A-->>U: Текущий статус и доступный результат
```

Предлагаемый контракт: `tasks` содержит JobCreated и JobFinalizationFailed, `results` — JobStarted, JobCompleted, JobFailed. JobFinalized можно направлять в отдельную очередь аудита. Каждое событие содержит `event_id`, `job_id`, `type` и данные события; `event_id` уникален для факта, `job_id` связывает шаги саги.

### 3. Transactional Outbox

Точки dual write в ДЗ-10:

- [`service-a/main.py`](service-a/main.py), `create_job()`: запись в `jobs[job_id]` предшествует `basic_publish` в `tasks`. Если публикация не подтверждена, запись остаётся в памяти, а клиент получает 503; результат публикации может быть неопределённым.
- [`service-b/main.py`](service-b/main.py), `handle()`: запись в `completed[job_id]` предшествует `basic_publish` в `results`. При сбое между операциями результат может не дойти до A; после перезапуска кэш теряется. Повтор задачи в текущем процессе использует кэш, но снова публикует результат.

В каждой локальной БД создаётся таблица `outbox`:

| Поле | Тип | Назначение |
|---|---|---|
| id | UUID PRIMARY KEY | Идентификатор события |
| event_type | VARCHAR NOT NULL | Тип события |
| payload | JSONB NOT NULL | job_id и данные события |
| created_at | TIMESTAMPTZ NOT NULL | Время создания |
| published_at | TIMESTAMPTZ NULL | Время подтверждённой публикации |

Изменение бизнес-состояния и вставка события в outbox выполняются в одной транзакции. В новой архитектуре A возвращает 202 после COMMIT, не ожидая RabbitMQ. Если транзакция не завершилась, задача не считается принятой.

```mermaid
flowchart TD
    S[Service A или B] --> J
    subgraph TX[Одна локальная транзакция БД]
        J[Изменение jobs или work] --> O[INSERT в outbox]
        O --> C[COMMIT]
    end
    C --> R[Relay: чтение неопубликованных записей]
    R --> Q[RabbitMQ: публикация с event_id]
    Q --> P{Publisher Confirm получен?}
    P -->|Да| M[UPDATE published_at]
    P -->|Нет| R
```

Релей выбирает записи с `published_at IS NULL`, например по created_at и id. Для простоты один экземпляр релея на БД. Он публикует persistent-сообщение с `message_id = outbox.id`, проверяет маршрутизацию (`mandatory=True`) и ожидает Publisher Confirm. Только после успешного подтверждения обновляет published_at отдельной транзакцией. При ошибке повторяет с задержкой. Если сбой произошёл после подтверждения, но до обновления БД, событие отправится повторно с тем же идентификатором. Поэтому гарантируется доставка как минимум один раз при восстановлении инфраструктуры, а не exactly-once.

### 4. Идемпотентный обработчик

Сейчас A проверяет статус DONE в `receive()`, а B использует словарь `completed` в `handle()`. Защита действует только до перезапуска. Предлагается таблица `processed` в каждой БД: `event_id UUID PRIMARY KEY`, `processed_at TIMESTAMPTZ NOT NULL`. Дополнительно `jobs.job_id` и `work.job_id` уникальны.

| Повторное событие | Service A | Service B |
|---|---|---|
| JobCreated | Не подписан | Не создаёт второй work и не запускает вторую обработку |
| JobCompleted | Не изменяет DONE повторно и не создаёт второй JobFinalized | Не подписан на results, повтор не обрабатывает |
| JobFailed | Не повторяет компенсацию, сохраняет FAILED | Не подписан на results |
| JobFinalizationFailed | Не подписан | Не аннулирует результат повторно и не создаёт второй JobFailed |

Обработчик атомарно вставляет event_id через `INSERT ... ON CONFLICT DO NOTHING`. Если вставки нет, это повтор: завершает транзакцию и подтверждает сообщение. Иначе проверяет допустимый переход статуса, обновляет бизнес-данные и при необходимости добавляет outbox в той же транзакции. ACK отправляется только после COMMIT. При временной ошибке — rollback и повторная доставка. Запоздалый JobStarted не меняет DONE или FAILED. Конфликтующие терминальные события с разными ID не перезаписывают итоговый статус, а фиксируются для разбора. Для одного job_id переходы сериализуются блокировкой строки или условным UPDATE.

В B обработчик JobCreated сохраняет устойчивую запись work со статусом PROCESSING, processed и outbox JobStarted в одной транзакции. После ACK отдельный локальный исполнитель подбирает незавершённые work, вычисляет статистику и атомарно сохраняет результат с JobCompleted. После перезапуска незавершённые work подбираются снова; уникальный job_id и условное обновление защищают от двойной фиксации результата. Вычисление текста само по себе не имеет внешних побочных эффектов.

```mermaid
flowchart TD
    A[Получить событие] --> B[BEGIN и INSERT processed ON CONFLICT DO NOTHING]
    B --> C{Новая запись?}
    C -->|Нет| F[COMMIT]
    C -->|Да| D[Проверить статус и изменить данные при допустимом переходе]
    D --> E[При необходимости INSERT outbox]
    E --> F
    F --> G[ACK RabbitMQ]
    D -->|Временная ошибка| H[ROLLBACK и повторная доставка]
```

### 5. План проверки

| Сценарий | Ожидаемый результат |
|---|---|
| Два JobCreated с одинаковым event_id | Одна запись work |
| Два JobCompleted с одинаковым event_id | Один переход DONE и один JobFinalized |
| Два JobFailed для другой задачи | Один переход FAILED |
| Повтор JobFinalizationFailed | Одна компенсация в B |
| Перезапуск после COMMIT до ACK | Повтор не меняет данные |
| RabbitMQ недоступен после COMMIT | Событие остаётся в outbox до восстановления |
| Сбой релея после публикации до отметки | Повтор с прежним event_id безопасен |
| Перезапуск B после регистрации work | Незавершённая работа возобновляется |