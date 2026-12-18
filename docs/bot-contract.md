# Договор «программа ↔ сервер бота», версия 1

Общий документ этапов 1–3. Менять формат — только здесь, с пометкой в конце. Без секретов: репозиторий публичный.

## Роли

- **Программа** (`E:\Smart Overlay`) пишет урок, распознаёт речь на ПК и отправляет журнал и слайды на сервер по HTTPS.
  С Telegram сама не общается и токена бота не знает.
- **Сервер** (отдельный приватный проект `E:\Smart Overlay Bot`) — бот, API, база, файлы, вызов ИИ.

## Журнал events.jsonl, schema 2

По строке JSON на событие; `t` и `end` — секунды от начала записи (монотонные часы). Незнакомые поля и события
пропускаются. Журналы без `schema` (старые) программа по-прежнему умеет читать.

- `start`: `type, t, title, wall` (как раньше) и новые: `schema: 2`, `recording_id` (uuid4), `started_utc` (ISO, `Z`),
  `tz_offset_min`, `meeting_name` (как в Teams, иначе ""), `trigger` (`manual|auto|schedule`), `language`,
  `asr_model`, `asr_device`, `app_version`
- `subject`: `t, preset_id, subject_id` (id предмета на сервере или null), `name`,
  `source` (`picked|schedule|remembered|default|unconfirmed`). Действует последнее событие.
- `phrase`: `t, end, text`, необязательные `key, speaker, lp` (avg_logprob), `nsp` (no_speech_prob)
- `slide`: `t, file, origin`; `slide_update`: `t, file, origin`; `mark`: `t`, необязательные `file, origin`
- `meeting`: `t, name` — название встречи сменилось
- `stop`: `t, reason` (`user|meeting_ended|schedule|app_exit|recovered`)

`origin`: `share_exact | share_trimmed | teams_window | monitor`. **На сервер уходят только файлы `share_*`.**
Снимки `monitor` и `teams_window` не покидают ПК. От отметок отправляется только время.

## Пресет в настройках

`{id, name, context, files, subject_id, group_name, hidden}`, необязательные `archived, subject_name`. `id` — uuid, постоянный; `subject_id` — связь с предметом
группы или пусто. Уроки расписания, банк ответов и запись ссылаются на `id`. Синхронизация не трогает `context`,
`files` и активный пресет; удалённый пользователем предмет помечается `hidden` и не возвращается.

## API сервера

База: `https://<домен>/api/v1`. JSON в UTF-8. Кроме `pair`, нужен заголовок `Authorization: Bearer <device_token>`.
Ошибка: `{"error": {"code": "...", "message": "..."}}`; 401 — доступ отозван, 426 — программу надо обновить.

| Запрос | Тело → ответ |
|---|---|
| `POST /pair` | `{code, device_name, app_version}` → `{device_token, device_id, user: {name}, group: {id, title}}` |
| `GET /me` | → `{user, group, device_id}` |
| `DELETE /me/device` | отвязать этот ПК → 204 |
| `GET /subjects` | → `{revision, subjects: [{id, name, archived}]}` |
| `GET /notes?known=<revision>` | → `{revision, same: true}`, если нового нет, иначе `{revision, notes: [{id, version, subject_id, started, about, recordings}]}` |
| `GET /notes/{id}` | → `{id, version, subject_id, started, text}`; 404 — удалён или переделывается |
| `POST /recordings` | `{start: <событие start>, subject: <последнее событие subject>}` → `{recording_id, status}`; повтор с тем же `recording_id` безопасен |
| `POST /recordings/{id}/heartbeat` | `{t, subject_id}` раз в минуту → 204 |
| `PUT /recordings/{id}/journal` | `events.jsonl` (`application/x-ndjson`, до 5 МБ) → 204; повтор заменяет |
| `PUT /recordings/{id}/files/{name}` | JPEG до 2 МБ, имя `slides/NNN.jpg`, заголовок `X-Content-SHA256` → 204 |
| `POST /recordings/{id}/complete` | `{files: [имена]}` → `{status, missing: [имена]}`; `missing` не пуст → `uploading` (дослать и повторить `complete`), предмет не подтверждён → `needs_subject`, иначе `processing` |
| `GET /recordings/{id}` | → `{status, post_url}`; `status`: `uploading|processing|needs_subject|published|failed` |

Код подключения одноразовый, живёт 10 минут, число попыток ограничено. Его выдаёт бот в личке тому, кто состоит в
группе. `device_token` на сервере хранится только хэшем, в программе — вне `config.toml` (DPAPI) и не отдаётся странице
настроек. Доступ проверяется заново, если человек вышел из группы.

Запись с `source: unconfirmed` (или без `subject_id`) не публикуется: бот спрашивает предмет в личке того, кто писал.

## Конспекты группы

`GET /notes` отдаёт опубликованные конспекты группы этого ПК с известным предметом — чьи бы записи в них ни вошли, новые
первыми, до 300. `text` — выжимка и расшифровка простым текстом, без имён записавших. `recordings` — `recording_id` только
своих записей: по ним программа не прикладывает к ответу один урок дважды. `version` растёт, когда конспект дополнили.
Программа спрашивает раз в 2 минуты, а при начале записи и смене предмета — сразу, хранит копию вне настроек, удаляет
исчезнувшие и стирает все, когда ПК отвязали.

## Изменения

- v1 — первая версия.
- v1, уточнение 18.12.2026 — `complete` возвращает настоящий `status`, а не всегда `processing`.
- v1, уточнения этапа 3, 18.12.2026 (совместимые):
  - Программа отправляет очищенный журнал: только события и поля из этого документа, без слайдов, которые не уходят
    (`teams_window`, `monitor`), и без `file, origin` у `mark`. Порядок — слайды, журнал, `complete`.
  - Отправляются только записи, начатые после того, как человек включил отправку.
  - После смены предмета опубликованной записи `status` снова проходит `processing` → `published`, а `post_url` меняется.
  - `post_url` бывает и у записи без выжимки; `failed` — публикация не удалась и сама не повторится.
  - `archived` у пресета — предмет в архиве (только отметка); `subject_name` — название предмета на сервере при прошлой
    сверке: переименованная тема переименовывает пресет, только если человек не дал ему своего названия.
- v1, дополнение 0.3.0, 18.12.2026 (совместимое): `GET /notes` и `GET /notes/{id}`. Старый сервер отвечает 404, программа
  переспрашивает раз в час. Предмет группы и пресет с тем же названием связываются без вопроса; спрашиваем, только если
  названия похожи, но не совпадают, или подходят несколько.
