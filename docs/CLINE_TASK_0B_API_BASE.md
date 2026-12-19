# Задание Cline: шаг 0b — адрес API YCLIENTS в конфиг

План: `docs/PLAN_GOOGLE_SHEETS.md`, раздел 14.8, пункт 1 («Адрес»).
Основание: YCLIENTS с 25.01.2027 блокирует `api.yclients.com` и старые
партнёрские токены. Адрес можно переключить **сейчас**: новый сервер принимает
текущие токены, JWT на этом шаге не нужен.

---

## Задание (копировать в Cline целиком)

```
Задача: вынести адрес API YCLIENTS в конфиг и сделать новым адресом
https://partner-api.yclients.ru/api/v1 по умолчанию.

Контекст (проверено 19.12.2026):
- Сейчас адрес зашит в export_yclients.py, строка 18:
  BASE_URL = "https://api.yclients.com/api/v1"
- Это единственное место: все запросы идут через api_get(), прямых
  requests.post/get в обход нет. В .env переопределения нет.
- Новый сервер с текущими токенами отдаёт те же ответы. Сверено на обоих
  адресах: /companies, /records/{id} (включая страницу 2 и meta.total_count),
  /staff/{id}, /company/{id}, /company/{id}/staff/schedule, /book_staff/{id},
  /clients/{id}. Коды совпадают, порядок id совпадает.
- JWT на этом шаге НЕ нужен. Меняем только адрес.

Менять только:
- export_yclients.py
- .env.example
- tests/test_yclients_data.py (дописать тесты, существующие не ломать)

Не трогать: dashboard/*, расчёты, .env, requirements.txt, другие тесты.

Требования:
1. BASE_URL читается из переменной окружения YCLIENTS_API_BASE.
   Если она пустая или не задана — значение по умолчанию
   "https://partner-api.yclients.ru/api/v1".
2. Значение читается в момент вызова api_get (или через функцию
   base_url()), а не только при импорте: тест должен уметь менять
   переменную окружения без перезагрузки модуля.
   Если выберешь чтение при импорте — обоснуй в отчёте, но тест на
   подмену env всё равно обязателен.
3. Хвостовой слэш обрабатывается как раньше: значение с "/" в конце и без
   него даёт один и тот же URL. Сохрани текущую нормализацию
   BASE_URL.rstrip('/').
4. Пустое или пробельное значение переменной не должно давать URL без хоста:
   подставляется адрес по умолчанию.
5. В .env.example добавить YCLIENTS_API_BASE с новым адресом и коротким
   комментарием, что старое значение — только на время перехода.
6. Добавить в tests/test_yclients_data.py тесты без сети (подменять
   session.get):
   - по умолчанию используется partner-api.yclients.ru;
   - YCLIENTS_API_BASE переопределяет адрес;
   - значение с хвостовым слэшем не даёт двойного слэша;
   - пустое значение даёт адрес по умолчанию;
   - ретраи api_get не изменились: 429 повторяется, 403 не повторяется.
   Сеть в тестах не использовать.

Запрещено:
- читать целиком файлы > 20 КБ (who_to_invite_ui.py, who_to_invite.py,
  visit_history.py, client_profiles.py, app.py, tests/test_who_to_invite.py);
- создавать и переписывать файлы через PowerShell heredoc;
- запускать полный прогон тестов (unittest discover -s tests);
- менять сигнатуры api_get, build_session, load_config.

Проверка (одна команда):
.\.venv\Scripts\python.exe -m pytest tests/test_yclients_data.py tests/test_yclients_integration.py -q --tb=line 2>&1 | Select-Object -Last 20

Готово, когда:
- тесты выше проходят;
- при пустой YCLIENTS_API_BASE запрос идёт на
  https://partner-api.yclients.ru/api/v1/...;
- при YCLIENTS_API_BASE=https://api.yclients.com/api/v1 запрос идёт на
  старый адрес (обратная совместимость);
- поведение ретраев и разбора ответа не изменилось.

Остановись и спроси, если:
- нужно тронуть файл вне списка;
- тест падает не по причине правки;
- появилось сомнение в значении адреса или формате заголовка.

В конце ответа: изменённые файлы, команда проверки и результат одной строкой,
что осталось. Не пересказывай код.
```

---

## Что проверить в ответе Cline (чек-лист)

Базовая линия до правки (проверено 19.12.2026): `14 passed in 1.44s` — те же
две команды. После правки число тестов должно вырасти на 5 и все проходить.

| Пункт | Как проверить |
| --- | --- |
| Адрес по умолчанию новый | `grep -n "partner-api" export_yclients.py` |
| Старого адреса не осталось как основного | `grep -rn "api.yclients.com" --include=*.py .` — только в комментарии/примере |
| Env читается | `YCLIENTS_API_BASE` упомянут в `export_yclients.py` и `.env.example` |
| Сеть в тестах не используется | в новых тестах есть подмена `session.get`, нет `requests.get(` |
| Ретраи не тронуты | `git diff export_yclients.py` — блок `for attempt in range(1, MAX_RETRIES + 1)` без изменений |
| Не затронуто лишнее | `git status --short` — только 3 файла задания |

Если в диффе появились `dashboard/*` или полный прогон тестов — отклонить и
вернуть с указанием на `.clinerules`.

---

## Дымовая проверка после правки (вручную, не в Cline)

Один запрос живьём на новом адресе с текущими токенами:

```powershell
.\.venv\Scripts\python.exe -c "import sys; sys.path.insert(0,'.'); import export_yclients as yc; c=yc.load_config(); print('BASE_URL:', yc.BASE_URL); print('filialov:', len(yc.fetch_my_companies(yc.build_session(c['partner_token'], c['user_token']))))"
```

Ожидаемо после правки: `BASE_URL: https://partner-api.yclients.ru/api/v1` и
`filialov: 4`. До правки скрипт печатает старый адрес — это и есть проверка,
что переключение произошло.

Старое поведение для сравнения (проверено 19.12.2026):

```
BASE_URL: https://api.yclients.com/api/v1
filialov: 4
```
