# Async Jobs — FastAPI + RabbitMQ

## Запуск

```sh
docker compose up --build
```

Дождитесь запуска Uvicorn и сообщения `Waiting for tasks` в логах. API: http://localhost:8000/docs. Management UI: http://localhost:15672 (guest / guest, только для локальной разработки).

## Проверка

В другом терминале (Bash, Git Bash или WSL):

```sh
curl -i -X POST http://localhost:8000/jobs \
  -H 'Content-Type: application/json' \
  -d '{"text":"Hello RabbitMQ"}'
```

Ожидаемый ответ без ожидания обработки (UUID будет другим):

```http
HTTP/1.1 202 Accepted

{"id":"<UUID>","status":"ACCEPTED"}
```

Скопируйте полученный UUID вместо `<UUID>`:

```sh
ID='<UUID>'
curl -s "http://localhost:8000/jobs/$ID"
sleep 3
curl -s "http://localhost:8000/jobs/$ID"
```

Первый GET, если выполнен до завершения обработки, возвращает ACCEPTED. Второй при отсутствии очереди ожидания возвращает HTTP 200 и примерно такой JSON:

```json
{"id":"<UUID>","status":"DONE","result":{"words":2,"characters":14},"completedAt":"2026-11-28T09:00:00+00:00"}
```

Неизвестный ID — 404, пустой текст — 422. При неподтверждённой публикации POST возвращает 503. Время ответа POST включает подключение к брокеру и подтверждение публикации, но не 2,5 секунды работы worker.

## Очереди и контракт

В Management UI откройте Queues and Streams: `tasks` и `results`. Обе durable. При быстрой обработке Ready может быть 0 — это нормально. Для наблюдения за накоплением задач можно остановить worker: `docker compose stop worker`, отправить POST и затем `docker compose start worker`.

- tasks: JSON `{id, text}`.
- results: JSON `{type: "JobCompleted", id, result: {words, characters}, completedAt}`. Время в UTC, ISO 8601.
- API слушает results и обновляет состояние в памяти.

## Почему 202 Accepted?

Запрос принят, брокер подтвердил публикацию, но задача ещё не обязательно выполнена. Клиент узнаёт результат через GET. При нагрузке ожидание может превышать 3 секунды.

