# Этап 1 → этап 3: что использовать в E:\Smart Overlay

Договор docs/bot-contract.md не менялся. Ничего не закоммичено.

## Пресеты и предметы (smart_overlay/config.py)
- `new_preset(name, **поля)` — пресет с uuid и всеми полями договора (`subject_id`, `group_name`, `hidden`).
- `find_preset(cfg, id)` — не находит скрытые; `visible_presets(cfg)`; `active_preset(cfg)`; `preset_name(cfg, id)`.
- `drop_preset(cfg, id)` — предмет группы (`subject_id` не пуст) помечает `hidden=True`, обычный удаляет; чистит ссылки
  в `presets.active` и уроках. Синхронизация: скрытые НЕ возвращать, искать их в `cfg["presets"]["items"]` по `subject_id`.
- Менять настройки только через `ConfigStore.update(fn) -> (old, new)`, затем `Controller._apply` (сигнал `settings_changed`).
- Страница настроек `subject_id/group_name/hidden` не присылает и не может изменить. Неизвестные ключи пресета сохраняются.
- Банк ответов, уроки, `presets.active` ссылаются на id. Новый тип секции схемы («Telegram») — обычная секция SCHEMA.

## Журнал (smart_overlay/lecture.py, lecture_notes.py)
- `read_events(folder)` — события без битых строк; `lecture_notes.load(folder)` → `recording_id, preset_id, subject, stopped`.
- `shareable_files(folder)` — единственный список снимков, которые можно слать: слайды, у которых все события
  (`slide` + `slide_update`) с `share_exact`/`share_trimmed`. Отметки (`marks/`) туда не входят; старые журналы → пусто.
- Предмет — ПОСЛЕДНЕЕ событие `subject`. «Без предмета»: `preset_id: ""`, `subject_id: null`, `name: ""`.
  `source: unconfirmed` — человек не подтвердил (локально конспект при этом прикрепляется к предложенному пресету).
- `unfinished(root)` — без `stop`; папка с открытым журналом пропускается (Windows: переименование в себя).
- Восстановленные: `stop.reason = "recovered"`.

## Куда встроить отправку (smart_overlay/app.py)
- Обычный конец: `_make_notes` (фоновый поток, после `recorder.stop(reason)`, журнал уже закрыт).
- Выход из программы: `_finish_at_exit` — сеть там не ждать, отправить при следующем запуске.
- Восстановление: `_recover_lectures` (фон при запуске).
  Надёжнее очередь «закрытые журналы, которые ещё не отправлены» и проверка при запуске, чем вызов только в `_make_notes`.
- Предмет идущей записи: `recorder.set_subject(preset | None, source)`, окно — `Controller.choose_subject()`.
- Предмет после остановки сменить нельзя (окна для этого нет): понадобится для unconfirmed — решать в этапе 3.

## Ожидание последних фраз
- После «Стоп» до 15 минут, пока очередь движется (120 с без движения — конец); при выходе до 60 с. Остаток виден на панели.
  Событие `stop` и вызов `_make_notes` поэтому могут прийти через минуты после остановки.
- `Pipeline.stop(successor)` передаёт нераспознанную очередь новому конвейеру.
