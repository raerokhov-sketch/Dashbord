"""Разовая миграция JSON-журналов контактов в `contact_events`.

Dry-run по умолчанию: скрипт только читает источники, считает, что
перенесётся, и показывает отчёт. Рабочая база не меняется. Запись — только с
флагом `--apply`, каждый источник пишется одной транзакцией с
`source='migration'`; повторный запуск ничего не дублирует (уникальный индекс
`contact_events`), дубли считаются и попадают в отчёт.

Правила переноса (дата контакта — дата окна задачи или записи, не момент
миграции):

* `call_results.json` → `booked / rescheduled / refused / callback`
  (`callback_date` = дата напоминания без времени);
* `invite_marks.json` → `contacted` (дата отметки);
* `admin_task_status_<филиал>.json` → `contacted` (+ канал), «Напомнить
  через» → `callback`, чекбокс → `do_not_disturb`; дата — `window_start`;
* `client_invites.json` → `do_not_disturb / refused / contact_allowed /
  contacted` по истории контактов;
* `contact_marks` → только строки с реальной меткой (`has_mark`), дата —
  `work_date`; строки-предложения без метки не переносятся.

Телефоны в отчёте маскируются (`****1234`).
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.admin_task_status import (  # noqa: E402
    default_admin_task_status_path,
    load_status,
)
from dashboard.call_results import (  # noqa: E402
    default_call_results_path,
    load_legacy_results,
    load_results,
)
from dashboard.client_invites import load_client_invites  # noqa: E402
from dashboard.contact_log import (  # noqa: E402
    ContactLogStore,
    default_contact_log_path,
    has_mark,
)
from dashboard.contact_store import (  # noqa: E402
    KIND_BOOKED,
    KIND_CALLBACK,
    KIND_CONTACT_ALLOWED,
    KIND_CONTACTED,
    KIND_DO_NOT_DISTURB,
    KIND_REFUSED,
    KIND_RESCHEDULED,
    SOURCE_MIGRATION,
    TABLE,
    ContactStoreError,
    ensure_schema,
    exclusions,
    mask_phone,
)
from dashboard.invite_marks import (  # noqa: E402
    default_invite_marks_path,
    load_legacy_marks,
    load_marks,
    parse_key,
)
from dashboard.visit_history import normalize_client_key  # noqa: E402

COMPANIES = ("78021", "99817", "183947", "578943")
KIND_BY_RESULT = {
    "booked": KIND_BOOKED,
    "rescheduled": KIND_RESCHEDULED,
    "refused": KIND_REFUSED,
    "callback_later": KIND_CALLBACK,
}
KIND_BY_EVENT = {
    "contact_prohibited": KIND_DO_NOT_DISTURB,
    "refused": KIND_REFUSED,
    "contact_allowed": KIND_CONTACT_ALLOWED,
    "invitation": KIND_CONTACTED,
}
CHANNELS = {"whatsapp", "telegram", "call", "звонок"}
KEY_CLIENTS = ("79859772762", "79778016650", "79309796210", "79309796218")


@dataclass
class SourceReport:
    """Что прочитано, что переносится и почему отброшено — по источнику."""

    name: str
    read: int = 0
    ready: int = 0
    duplicates: int = 0
    rejected: Counter = field(default_factory=Counter)
    kinds: Counter = field(default_factory=Counter)
    first_day: date | None = None
    last_day: date | None = None

    def reject(self, reason: str, count: int = 1) -> None:
        self.rejected[reason] += count

    def accept(self, row: Mapping[str, Any]) -> None:
        self.ready += 1
        self.kinds[str(row["kind"])] += 1
        day = date.fromisoformat(str(row["contacted_at"]))
        if self.first_day is None or day < self.first_day:
            self.first_day = day
        if self.last_day is None or day > self.last_day:
            self.last_day = day

    @property
    def rejected_total(self) -> int:
        return sum(self.rejected.values())


@dataclass
class Plan:
    """Строки к переносу и отчёт по источникам."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    reports: dict[str, SourceReport] = field(default_factory=dict)

    def report(self, name: str) -> SourceReport:
        return self.reports.setdefault(name, SourceReport(name))


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _row(
    *,
    company_id: str,
    client_key: str,
    kind: str,
    contacted_at: date,
    channel: str = "",
    callback_date: date | None = None,
    comment: str = "",
    admin_name: str = "",
    category: str = "",
    staff_id: str = "",
    release_id: str = "",
    now: datetime,
) -> dict[str, Any]:
    return {
        "company_id": company_id,
        "client_key": client_key,
        "category": category,
        "staff_id": staff_id,
        "contacted_at": contacted_at.isoformat(),
        "channel": channel,
        "kind": kind,
        "callback_date": callback_date.isoformat() if callback_date else None,
        "comment": comment,
        "admin_name": admin_name,
        "source": SOURCE_MIGRATION,
        "release_id": release_id,
        "imported_at": now.isoformat(timespec="seconds"),
    }


def _prepare(
    plan: Plan,
    report: SourceReport,
    *,
    company_id: Any,
    raw_key: Any,
    kind: str,
    contacted_at: date | None,
    legacy: bool = False,
    now: datetime | None = None,
    **options: Any,
) -> None:
    """Проверить ключ и дату: отбросить с причиной или добавить строку."""
    if legacy:
        report.reject("legacy-ключ без филиала")
        return
    company = _text(company_id)
    if not company.isdigit():
        report.reject("не указан филиал")
        return
    key = normalize_client_key(raw_key)
    if key is None:
        report.reject("пустой или некорректный client_key")
        return
    if contacted_at is None:
        report.reject("нет даты контакта")
        return
    row = _row(
        company_id=company,
        client_key=key,
        kind=kind,
        contacted_at=contacted_at,
        now=now or datetime.now(),
        **options,
    )
    row["_origin"] = report.name
    plan.rows.append(row)
    report.accept(row)


def collect_call_results(path: Path, plan: Plan, *, now: datetime) -> None:
    """`call_results.json`: результат звонка и напоминание перезвона."""
    report = plan.report("call_results.json")
    if not path.exists():
        return
    results = load_results(path)
    legacy = load_legacy_results(path)
    report.read = len(results) + len(legacy)
    for _key in legacy:
        report.reject("legacy-ключ без филиала")
    for key, item in results.items():
        parsed = parse_key(str(key))
        result = _text(getattr(item, "result", ""))
        kind = KIND_BY_RESULT.get(result)
        if kind is None:
            report.reject("неизвестный результат звонка")
            continue
        due = _day(getattr(item, "reminder_at", None))
        if kind == KIND_CALLBACK and due is None:
            report.reject("перезвон без даты")
            continue
        company = _text(getattr(item, "company_id", "")) or (
            parsed.company_id if parsed else ""
        )
        client = _text(getattr(item, "client_key", "")) or (
            parsed.client_key if parsed else ""
        )
        _prepare(
            plan,
            report,
            company_id=company,
            raw_key=client,
            kind=kind,
            contacted_at=_day(getattr(item, "recorded_at", None))
            or (_day(parsed.window_start) if parsed else None),
            callback_date=due,
            category=_text(getattr(item, "category", "")),
            legacy=bool(parsed is not None and parsed.is_legacy),
        )


def collect_invite_marks(path: Path, plan: Plan, *, now: datetime) -> None:
    """`invite_marks.json`: ручная отметка «обработано» — контакт."""
    report = plan.report("invite_marks.json")
    if not path.exists():
        return
    marks = load_marks(path)
    legacy = load_legacy_marks(path)
    report.read = len(marks) + len(legacy)
    for _key in legacy:
        report.reject("legacy-ключ без филиала")
    for key, stamp in marks.items():
        parsed = parse_key(str(key))
        _prepare(
            plan,
            report,
            company_id=parsed.company_id if parsed else "",
            raw_key=parsed.client_key if parsed else "",
            kind=KIND_CONTACTED,
            contacted_at=_day(stamp)
            or (_day(parsed.window_start) if parsed else None),
            category=parsed.category if parsed else "",
        )


def collect_admin_task_status(
    directory: Path | None, plan: Plan, *, now: datetime
) -> None:
    """`admin_task_status_<филиал>.json`: канал, напоминание, «не беспокоить»."""
    report = plan.report("admin_task_status_*.json")
    paths: list[Path] = []
    if directory is not None:
        paths = sorted(directory.glob("admin_task_status_*.json"))
    else:
        paths = [default_admin_task_status_path(company) for company in COMPANIES]
    for path in paths:
        if not path.exists():
            continue
        for key, entry in load_status(path).items():
            report.read += 1
            parsed = parse_key(str(key))
            company = _text(getattr(entry, "company_id", "")) or (
                parsed.company_id if parsed else ""
            )
            client = _text(getattr(entry, "client_key", "")) or (
                parsed.client_key if parsed else ""
            )
            day = _day(getattr(entry, "window_start", "")) or (
                _day(parsed.window_start) if parsed else None
            )
            channel = _text(getattr(entry, "contact_status", ""))
            due = _day(getattr(entry, "remind_at", None))
            category = _text(getattr(entry, "category", ""))
            created = 0
            if channel:
                _prepare(
                    plan,
                    report,
                    company_id=company,
                    raw_key=client,
                    kind=KIND_CONTACTED,
                    contacted_at=day,
                    channel=channel,
                    category=category,
                    legacy=bool(parsed is not None and parsed.is_legacy),
                )
                created += 1
            if due is not None:
                _prepare(
                    plan,
                    report,
                    company_id=company,
                    raw_key=client,
                    kind=KIND_CALLBACK,
                    contacted_at=day,
                    channel=channel,
                    callback_date=due,
                    category=category,
                )
                created += 1
            if bool(getattr(entry, "do_not_disturb", False)):
                _prepare(
                    plan,
                    report,
                    company_id=company,
                    raw_key=client,
                    kind=KIND_DO_NOT_DISTURB,
                    contacted_at=day,
                    channel=channel,
                    category=category,
                )
                created += 1
            if not created:
                report.reject("нет отметок администратора")


def collect_client_invites(path: Path, plan: Plan, *, now: datetime) -> None:
    """`client_invites.json`: запреты, отказы, разрешения и приглашения."""
    report = plan.report("client_invites.json")
    if not path.exists():
        return
    state = load_client_invites(path)
    events = list(state.get("contact_history") or [])
    report.read = len(events)
    for event in events:
        kind = KIND_BY_EVENT.get(_text(event.get("event_type")))
        if kind is None:
            report.reject("прочие события истории")
            continue
        _prepare(
            plan,
            report,
            company_id=event.get("company_id"),
            raw_key=event.get("client_id"),
            kind=kind,
            contacted_at=_day(event.get("created_at")),
            comment=_text(event.get("note")),
            category=_text(event.get("service_group")),
        )


def collect_contact_marks(path: Path, plan: Plan, *, now: datetime) -> None:
    """`contact_marks`: только строки с реальной меткой администратора."""
    report = plan.report("contact_marks")
    if not path.exists():
        return
    rows = ContactLogStore(path).get_marks()
    report.read = len(rows)
    for row in rows:
        if not has_mark(row):
            report.reject("строка без метки (предложение к звонку)")
            continue
        company = _text(row.get("company_id"))
        client = _text(row.get("client_key"))
        day = _day(row.get("work_date"))
        channel = _text(row.get("contact_status"))
        comment = _text(row.get("comment"))
        release = _text(row.get("release_id"))
        category = _text(row.get("category"))
        staff = _text(row.get("staff_id"))
        created = 0

        def accept(kind: str, **options: Any) -> None:
            nonlocal created
            payload: dict[str, Any] = {
                "channel": channel,
                "comment": comment,
                "category": category,
                "staff_id": staff,
                "release_id": release,
            }
            payload.update(options)
            _prepare(
                plan,
                report,
                company_id=company,
                raw_key=client,
                kind=kind,
                contacted_at=day,
                **payload,
            )
            created += 1

        if channel:
            accept(KIND_CONTACTED)
        if _text(row.get("next_action")).lower() == "перезвонить клиенту":
            due = _day(row.get("callback_date"))
            if due is None:
                report.reject("перезвон без даты")
            else:
                accept(KIND_CALLBACK, callback_date=due)
        if bool(row.get("do_not_disturb")):
            accept(KIND_DO_NOT_DISTURB, channel="")
        if not created:
            accept(KIND_CONTACTED, channel="")


def _signature(row: Mapping[str, Any]) -> tuple[str, str, str, str, str, str]:
    """Подпись строки: совпадает с уникальным индексом `contact_events`."""
    return (
        str(row["company_id"]),
        str(row["client_key"]),
        str(row["contacted_at"]),
        str(row["kind"]),
        str(row["source"]),
        str(row["release_id"] or ""),
    )


def existing_signatures(db_path: Path) -> set[tuple[str, str, str, str, str, str]]:
    """Что уже записано в базе: повторный запуск это пропускает."""
    if not db_path.exists():
        return set()
    sql = (
        "SELECT company_id, client_key, contacted_at, kind, source, release_id"
        f" FROM {TABLE}"
    )
    connection = sqlite3.connect(db_path)
    try:
        try:
            rows = connection.execute(sql).fetchall()
        except sqlite3.OperationalError:
            return set()
    finally:
        connection.close()
    return {tuple(str(value or "") for value in row) for row in rows}


def deduplicate(plan: Plan, db_path: Path) -> list[dict[str, Any]]:
    """Убрать дубли: повтор внутри плана и уже записанные события.

    Счётчики источников пересчитываются по фактически переносимым строкам,
    чтобы «перенесётся» и распределение `kind` сходились.
    """
    keys = existing_signatures(db_path)
    unique: list[dict[str, Any]] = []
    for row in plan.rows:
        signature = _signature(row)
        report = plan.reports[row["_origin"]]
        if signature in keys:
            report.duplicates += 1
            continue
        keys.add(signature)
        unique.append(row)
    for report in plan.reports.values():
        report.ready = 0
        report.kinds = Counter()
        report.first_day = None
        report.last_day = None
    for row in unique:
        plan.reports[row["_origin"]].accept(row)
    plan.rows = unique
    return unique


def apply_plan(rows: Iterable[Mapping[str, Any]], db_path: Path) -> tuple[int, int]:
    """Записать план одной транзакцией. Вызывается только с `--apply`."""
    columns = [
        "company_id",
        "client_key",
        "category",
        "staff_id",
        "contacted_at",
        "channel",
        "kind",
        "callback_date",
        "comment",
        "admin_name",
        "source",
        "release_id",
        "imported_at",
    ]
    ensure_schema(db_path)
    placeholders = ", ".join("?" for _ in columns)
    sql = (
        f"INSERT OR IGNORE INTO {TABLE} ({', '.join(columns)}) "
        f"VALUES ({placeholders})"
    )
    inserted = 0
    total = 0
    connection = sqlite3.connect(db_path)
    try:
        with connection:
            for row in rows:
                total += 1
                cursor = connection.execute(
                    sql, [row.get(name) for name in columns]
                )
                inserted += 1 if cursor.rowcount > 0 else 0
    finally:
        connection.close()
    return inserted, total - inserted


def simulate(
    rows: Iterable[Mapping[str, Any]],
    db_path: Path,
    *,
    today: date,
) -> dict[str, dict[str, Any]]:
    """Посчитать паузу и перезвоны на копии базы.

    Рабочая база не меняется: копия делается во временный каталог, план
    вставляется в неё, правила считаются по копии.
    """
    materialized = list(rows)
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory) / "contact_log.sqlite3"
        if db_path.exists():
            shutil.copy2(db_path, temp)
        ensure_schema(temp)
        apply_plan(materialized, temp)
        companies = sorted({str(row["company_id"]) for row in materialized})
        result: dict[str, dict[str, Any]] = {}
        for company in companies:
            rules = exclusions(company, today, allow_today_ui=False, path=temp)
            week: dict[str, int] = {}
            for offset in range(0, 8):
                day = today + timedelta(days=offset)
                due = exclusions(
                    company, day, allow_today_ui=False, path=temp
                ).callbacks_due
                week[day.isoformat()] = len(due)
            result[company] = {
                "paused": len(rules.paused),
                "blocked": len(rules.blocked),
                "callbacks_today": len(rules.callbacks_due),
                "callbacks_week": week,
            }
        return result


def _print_sources(plan: Plan) -> None:
    """1. Таблица «источник: прочитано / перенесётся / отброшено / дубли»."""
    print("--- 1. Источники ---")
    print(f"{'источник':<28}{'прочит.':>9}{'перенос':>9}{'отброш.':>9}{'дубли':>7}")
    for report in plan.reports.values():
        print(
            f"{report.name:<28}{report.read:>9}{report.ready:>9}"
            f"{report.rejected_total:>9}{report.duplicates:>7}"
        )
    print()
    for report in plan.reports.values():
        if report.rejected:
            reasons = ", ".join(
                f"{reason} — {count}"
                for reason, count in report.rejected.most_common()
            )
            print(f"  {report.name}: отброшено — {reasons}")
    total_ready = sum(report.ready for report in plan.reports.values())
    total_dup = sum(report.duplicates for report in plan.reports.values())
    print(f"  Итого к переносу: {total_ready}, дублей: {total_dup}")


def _print_kinds(plan: Plan) -> None:
    """2. Распределение `kind` и диапазон дат по каждому источнику."""
    print("\n--- 2. Виды событий и диапазон дат ---")
    for report in plan.reports.values():
        kinds = (
            ", ".join(
                f"{kind}={count}" for kind, count in sorted(report.kinds.items())
            )
            or "—"
        )
        dates = (
            f"{report.first_day:%d.%m.%Y}…{report.last_day:%d.%m.%Y}"
            if report.first_day and report.last_day
            else "—"
        )
        print(f"  {report.name}: {kinds}; даты: {dates}")


def _print_key_clients(plan: Plan) -> None:
    """3. События для клиентов из задачи (телефоны маскируются)."""
    print("\n--- 3. Клиенты из задачи ---")
    for client in KEY_CLIENTS:
        rows = [row for row in plan.rows if row["client_key"] == client]
        print(f"  {mask_phone(client)}:")
        if not rows:
            print("    событий не будет")
            continue
        for row in sorted(rows, key=lambda item: (item["contacted_at"], item["kind"])):
            due = row["callback_date"] or "—"
            print(
                f"    {row['_origin']}: {row['kind']}, {row['contacted_at']}, "
                f"канал {row['channel'] or '—'}, перезвон {due}"
            )


def grep_client(data_dir: Path, needle: str) -> dict[str, int]:
    """Где вообще встречается номер: JSON-журналы и таблицы базы."""
    found: dict[str, int] = {}
    for path in sorted(data_dir.glob("*.json")):
        text = path.read_text(encoding="utf-8", errors="replace")
        count = text.count(needle)
        if count:
            found[path.name] = count
    db_path = data_dir / "contact_log.sqlite3"
    if db_path.exists():
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for table in ("contact_marks", "contact_events"):
                try:
                    count = connection.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE client_key = ?",
                        (needle,),
                    ).fetchone()[0]
                except sqlite3.OperationalError:
                    continue
                if count:
                    found[table] = int(count)
        finally:
            connection.close()
    return found


def _print_where_clients_are(data_dir: Path) -> None:
    """4. Где номер реально записан: подтверждение или опровержение."""
    print("\n--- 4. Где записаны номера задачи ---")
    for client in KEY_CLIENTS:
        found = grep_client(data_dir, client)
        text = ", ".join(f"{name}: {count}" for name, count in found.items())
        print(f"  {mask_phone(client)}: {text or 'нигде не записан'}")


def _print_simulation(plan: Plan, db_path: Path, *, today: date) -> None:
    """5. Пауза на сегодня и перезвоны на сегодня и ближайшие 7 дней."""
    print(f"\n--- 5. После миграции на {today:%d.%m.%Y} ---")
    simulation = simulate(plan.rows, db_path, today=today)
    for company, data in simulation.items():
        print(
            f"  филиал {company}: пауза 21 день — {data['paused']} клиентов, "
            f"«не беспокоить»/отказ — {data['blocked']}, "
            f"перезвон сегодня — {data['callbacks_today']}"
        )
        week = ", ".join(
            f"{date.fromisoformat(day):%d.%m}={count}"
            for day, count in data["callbacks_week"].items()
        )
        print(f"    перезвоны по дням (0–7): {week}")


def _print_rejection_leaders(plan: Plan) -> None:
    """6. Источники, где отброшено больше 20% строк."""
    print("\n--- 6. Источники с отбраковкой больше 20% ---")
    leaders = []
    for report in plan.reports.values():
        if report.read == 0:
            continue
        share = report.rejected_total / report.read
        if share > 0.2:
            leaders.append(f"{report.name}: {share:.0%}")
    print("  " + (", ".join(leaders) if leaders else "нет"))


def print_report(
    plan: Plan, *, today: date, db_path: Path, data_dir: Path
) -> None:
    """Полный отчёт dry-run: ничего не меняет."""
    print("=== Миграция контактов в contact_events: DRY-RUN ===")
    print(f"База: {db_path}")
    print(f"Каталог данных: {data_dir}")
    print(f"Расчётная дата: {today:%d.%m.%Y}")
    print()
    _print_sources(plan)
    _print_kinds(plan)
    _print_key_clients(plan)
    _print_where_clients_are(data_dir)
    _print_simulation(plan, db_path, today=today)
    _print_rejection_leaders(plan)


def main(argv: list[str] | None = None) -> int:
    """Точка входа: по умолчанию dry-run, запись — только с `--apply`."""
    parser = argparse.ArgumentParser(
        description="Перенос JSON-журналов контактов в contact_events (dry-run)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="записать план в базу (по умолчанию только отчёт)",
    )
    parser.add_argument("--db", default=None, help="путь к contact_log.sqlite3")
    parser.add_argument("--data-dir", default=None, help="каталог dashboard/.data")
    parser.add_argument("--today", default=None, help="дата расчёта ГГГГ-ММ-ДД")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "dashboard" / ".data"
    db_path = Path(args.db) if args.db else default_contact_log_path()
    today = date.fromisoformat(args.today) if args.today else date.today()
    now = datetime.now()

    plan = Plan()
    collect_call_results(data_dir / "call_results.json", plan, now=now)
    collect_invite_marks(data_dir / "invite_marks.json", plan, now=now)
    collect_admin_task_status(data_dir, plan, now=now)
    collect_client_invites(data_dir / "client_invites.json", plan, now=now)
    collect_contact_marks(db_path, plan, now=now)
    deduplicate(plan, db_path)
    print_report(plan, today=today, db_path=db_path, data_dir=data_dir)

    if args.apply:
        inserted, skipped = apply_plan(plan.rows, db_path)
        print(f"\nЗаписано: {inserted}, пропущено дублей: {skipped}")
    else:
        print("\nDry-run: база не изменена. Запись — с флагом --apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
