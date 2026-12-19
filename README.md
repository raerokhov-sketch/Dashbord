# Выгрузка сотрудников и услуг YCLIENTS в Excel

Отдельный read-only дашборд плановой выручки, свободных вариантов записи и рекомендаций по переносам на ближайшие три дня находится в [dashboard/README.md](dashboard/README.md).

План перевода рабочего места администратора на Google Таблицы (этапы 0–8, пилот на филиале `578943`) — [docs/PLAN_GOOGLE_SHEETS.md](docs/PLAN_GOOGLE_SHEETS.md). Текущее состояние проекта и будущие требования — [docs/PROJECT_STATE.md](docs/PROJECT_STATE.md).

Скрипт получает список сотрудников филиала `78021`, которые стоят в графике (`fired=0` и `schedule_till` не раньше сегодняшнего дня), и привязанные к ним услуги через YCLIENTS API. Результат сохраняется в `yclients_78021_staff_services_price.xlsx`.

Для списка сотрудников используется рабочий эндпоинт `GET /staff/{company_id}` (партнёрский токен). Эндпоинт `GET /company/{company_id}/staff/` часто возвращает `403` из‑за прав user-токена.

## Требования

- Python 3.10+
- Учётные данные партнёра и пользователя YCLIENTS

## Установка

```bash
python -m venv .venv
```

Windows (PowerShell):

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Linux / macOS:

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

## Настройка

1. Скопируйте пример окружения:

```bash
copy .env.example .env
```

или:

```bash
cp .env.example .env
```

2. Заполните в `.env` значения:

```env
YCLIENTS_PARTNER_ID=331
YCLIENTS_PARTNER_TOKEN=ваш_partner_token
YCLIENTS_USER_TOKEN=ваш_user_token
```

Токены не храните в коде и не коммитьте файл `.env`.

## Запуск

```bash
python export_yclients.py
```

После успешной выгрузки в консоли будет только количество сотрудников и строк услуг, без токенов.

## Структура Excel

| Лист | Содержание |
| --- | --- |
| Сотрудники | ID, ФИО, должность/специализация, телефон, email, активность, онлайн-запись |
| Услуги и тайминг | сотрудник, категория, услуга, цены, длительность (мин/сек), онлайн-запись |
| Прайс-лист | краткий прайс: сотрудник, категория, услуга, цены, длительность в минутах |
