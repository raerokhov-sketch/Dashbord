from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dashboard.daily_invite import (  # noqa: E402
    CONVERSION_ENV,
    DEFAULT_CONVERSION_PERCENT,
    REASON_NO_BUDGET,
    REASON_NO_FIT_INTERVAL,
    DailyInviteConfigError,
    build_daily_invites,
    build_day_funds,
    closed_keys,
    conversion_percent_from_env,
    daily_text_views,
    earliest_start,
    invite_mode_from_env,
    overlay_day_entries,
    pause_until_day,
    pick_starts,
    same_day_keys,
)
from dashboard.call_results import (  # noqa: E402
    RESULT_BOOKED,
    RESULT_CALLBACK_LATER,
    RESULT_REFUSED,
    RESULT_RESCHEDULED,
    CallResult,
)
from dashboard.invite_marks import mark_key  # noqa: E402
from dashboard.who_to_invite import FreeWindow, window_cards  # noqa: E402
from dashboard.admin_task import build_admin_task  # noqa: E402
from dashboard.daily_report import build_call_rows  # noqa: E402
from dashboard.discount_policy import (  # noqa: E402
    DiscountRule,
    DiscountRules,
    recommendation_for_card,
)
from dashboard.invite_queue import queue_rows  # noqa: E402
from test_who_to_invite import (  # noqa: E402
    COMPANY,
    CLIENT,
    NOW,
    TZ,
    catalog,
    due_visits,
    full_catalog,
    mixed_visits,
    monthly,
    profile,
    timing,
    window,
    ACTIVE,
    DUE_START,
)


def at(day_offset: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 10, hour, minute, tzinfo=TZ) + timedelta(days=day_offset)


def interval(
    staff_id: str,
    day_offset: int,
    hour: int,
    minutes: int,
    minute: int = 0,
) -> FreeWindow:
    start = at(day_offset, hour, minute)
    return FreeWindow(
        COMPANY, staff_id, "Анна" if staff_id == "11" else "Борис",
        start, start + timedelta(minutes=minutes),
    )


def run_daily(profiles, windows, cat=None, **kwargs):
    kwargs.setdefault("conversion_percent", 20)
    return build_daily_invites(
        profiles,
        windows,
        cat if cat is not None else full_catalog(),
        now=NOW,
        statuses=ACTIVE,
        **kwargs,
    )


def clients(result):
    return [
        client
        for item in result.windows
        for client in item.personal + item.others
    ]


def rules() -> DiscountRules:
    """Правила скидок для проверки текста: как в ежедневном отчёте."""
    return DiscountRules(
        hot=DiscountRule(0),
        warm_today=DiscountRule(10),
        warm_later=DiscountRule(0),
        warm_today_max_load_percent=70,
        cold_overload_percent=70,
        cold_overload_discount=DiscountRule(0),
        cold_mid_min_percent=30,
        cold_mid_discount=DiscountRule(15),
        cold_low_discount=DiscountRule(20),
    )


class ConfigTests(unittest.TestCase):
    def test_conversion_default_and_env(self) -> None:
        self.assertEqual(DEFAULT_CONVERSION_PERCENT, 20)
        self.assertEqual(conversion_percent_from_env(""), 20)
        self.assertEqual(conversion_percent_from_env("25"), 25)
        self.assertEqual(conversion_percent_from_env("25%"), 25)

    def test_bad_conversion_is_rejected(self) -> None:
        for bad in ("0", "101", "abc", "-5", "12.5"):
            with self.subTest(value=bad), self.assertRaises(DailyInviteConfigError):
                conversion_percent_from_env(bad)
        self.assertEqual(CONVERSION_ENV, "WHO_TO_INVITE_CONVERSION_PERCENT")

    def test_mode(self) -> None:
        self.assertEqual(invite_mode_from_env(""), "day")
        self.assertEqual(invite_mode_from_env("window"), "window")
        with self.assertRaises(DailyInviteConfigError):
            invite_mode_from_env("other")


class FundTests(unittest.TestCase):
    def test_fund_is_sum_of_intervals(self) -> None:
        funds = build_day_funds(
            [
                interval("11", 1, 10, 30),
                interval("11", 1, 12, 90),
                interval("11", 1, 15, 120),
                interval("11", 2, 10, 60),
            ]
        )

        first = funds[(COMPANY, "11", at(1, 0).date())]
        self.assertEqual(first.fund_minutes, 240)
        self.assertEqual(len(first.intervals), 3)
        self.assertEqual(funds[(COMPANY, "11", at(2, 0).date())].fund_minutes, 60)

    def test_overlapping_duplicate_is_not_counted_twice(self) -> None:
        funds = build_day_funds(
            [interval("11", 1, 10, 60), interval("11", 1, 10, 60)]
        )

        self.assertEqual(next(iter(funds.values())).fund_minutes, 60)

    def test_adjacent_intervals_are_not_merged(self) -> None:
        funds = build_day_funds(
            [interval("11", 1, 10, 60), interval("11", 1, 11, 60)]
        )

        fund = next(iter(funds.values()))
        self.assertEqual(fund.fund_minutes, 120)
        self.assertEqual(len(fund.intervals), 2)
        # Новое окно из двух соседних не получается: 90 минут не вмещается.
        self.assertEqual(fund.fitting(90), ())


class StartVariantsTests(unittest.TestCase):
    def test_one_per_part_of_day_earliest_first(self) -> None:
        fitting = [
            (at(1, 9), at(1, 11)),
            (at(1, 10), at(1, 12)),
            (at(1, 14), at(1, 16)),
            (at(1, 18), at(1, 20)),
            (at(1, 19), at(1, 21)),
        ]

        starts, note = pick_starts(fitting)

        self.assertEqual(
            [f"{item:%H:%M}" for item in starts], ["09:00", "14:00", "18:00"]
        )
        self.assertIn("утро", note)
        self.assertIn("всего 5", note)

    def test_fewer_than_three_shows_all(self) -> None:
        starts, note = pick_starts([(at(1, 14), at(1, 16))])

        self.assertEqual([f"{item:%H:%M}" for item in starts], ["14:00"])
        self.assertIn("показаны все", note)

    def test_fills_up_with_earliest_when_one_part_only(self) -> None:
        fitting = [
            (at(1, 9), at(1, 10)),
            (at(1, 10), at(1, 11)),
            (at(1, 11), at(1, 12)),
            (at(1, 11, 30), at(1, 12, 30)),
        ]

        starts, _ = pick_starts(fitting)

        self.assertEqual(
            [f"{item:%H:%M}" for item in starts], ["09:00", "10:00", "11:00"]
        )

    def test_today_starts_not_earlier_than_now_rounded_up(self) -> None:
        self.assertEqual(earliest_start(at(0, 12, 7)), at(0, 12, 15))
        self.assertEqual(earliest_start(at(0, 12, 15)), at(0, 12, 15))
        funds = build_day_funds([interval("11", 0, 12, 180, minute=30)])
        fund = next(iter(funds.values()))
        # «Сейчас» 12:00: интервал 12:30–15:30 уже начался позже, не трогаем.
        self.assertEqual(fund.fitting(60, at(0, 12, 0))[0][0], at(0, 12, 30))
        # «Сейчас» 14:10 → 14:15: остаётся 75 минут, 60 вмещается, 90 нет.
        late = earliest_start(at(0, 14, 10))
        self.assertEqual(fund.fitting(60, late)[0][0], at(0, 14, 15))
        self.assertEqual(fund.fitting(90, late), ())


class DailyQueueTests(unittest.TestCase):
    def test_client_is_not_tied_to_one_window(self) -> None:
        windows = [
            interval("11", 1, 10, 30),
            interval("11", 1, 12, 90),
            interval("11", 1, 15, 120),
        ]

        result = run_daily([profile(due_visits())], windows, branch=COMPANY)

        items = clients(result)
        self.assertEqual(len(items), 1)
        daily = items[0].daily
        self.assertEqual(daily.fund_minutes, 240)
        self.assertEqual(daily.day, at(1, 0).date())
        self.assertEqual(daily.fitting_text, ("12:00–13:30", "15:00–17:00"))
        self.assertEqual(
            [f"{item:%H:%M}" for item in daily.starts], ["12:00", "15:00"]
        )
        self.assertEqual(items[0].alternatives, ())

    def test_limit_formula_example(self) -> None:
        # 240 минут свободно, норматив 60, конверсия 20% → лимит 20.
        windows = [interval("11", 1, 10, 120), interval("11", 1, 14, 120)]

        result = run_daily([profile(due_visits())], windows, branch=COMPANY)

        daily = clients(result)[0].daily
        self.assertEqual(daily.fund_minutes, 240)
        self.assertEqual(daily.budget_minutes, 1200)
        self.assertEqual(daily.client_limit, 20)
        self.assertEqual(daily.conversion_percent, 20)

    def test_limit_rounds_down(self) -> None:
        # 100 / 60 * 5 = 8.33 → 8.
        result = run_daily(
            [profile(due_visits())], [interval("11", 1, 10, 100)], branch=COMPANY
        )

        self.assertEqual(clients(result)[0].daily.client_limit, 8)

    def test_conversion_is_configurable(self) -> None:
        windows = [interval("11", 1, 10, 120), interval("11", 1, 14, 120)]

        result = run_daily(
            [profile(due_visits())], windows, branch=COMPANY, conversion_percent=50
        )

        self.assertEqual(clients(result)[0].daily.client_limit, 8)

    def test_budget_limits_queue_by_conversion(self) -> None:
        # Фонд 60 мин, бюджет 60 × 100 / 20 = 300 мин; норматив 60 → 5 клиентов.
        people = [
            profile(
                monthly(DUE_START, 4, client=f"7916000100{index}", prefix=f"c{index}"),
                client=f"7916000100{index}",
            )
            for index in range(7)
        ]

        result = run_daily(people, [interval("11", 1, 10, 60)], branch=COMPANY)

        items = clients(result)
        self.assertEqual(len(items), 5)
        self.assertEqual(result.daily.in_queue, 5)
        self.assertEqual(result.windows[0].daily.used_minutes, 300)
        # Остальные — в «Кандидатах без окна» с причиной бюджета.
        self.assertEqual(len(result.daily.unplaced), 2)
        for _client, _name, _category, reason in result.daily.unplaced:
            self.assertIn(REASON_NO_BUDGET, reason)

    def test_client_moves_to_other_master_when_budget_is_full(self) -> None:
        # У Анны бюджет 300 мин (60 × 5), у Бориса — свой. Шестой обычный
        # клиент не помещается в бюджет Анны и уходит к Борису.
        people = [
            profile(
                mixed_visits(f"7916000200{index}"),
                client=f"7916000200{index}",
            )
            for index in range(6)
        ]
        windows = [interval("11", 1, 10, 60), interval("22", 1, 10, 60)]

        result = run_daily(people, windows, branch=COMPANY)

        placed = {
            client.client_key: window.staff_id
            for window in result.windows
            for client in window.personal + window.others
        }
        self.assertEqual(len(placed), 6)
        self.assertEqual(list(placed.values()).count("11"), 5)
        self.assertEqual(list(placed.values()).count("22"), 1)

    def test_personal_client_gets_budget_before_regular(self) -> None:
        # Бюджет 60 мин (конверсия 100%) — место только одно. Персональный
        # клиент мастера идёт первым, даже если его стадия хуже.
        personal = profile(due_visits(), client="79160003001")
        regular = profile(
            mixed_visits("79160003002", start=date(2026, 8, 15)),
            client="79160003002",
        )

        result = run_daily(
            [regular, personal],
            [interval("11", 1, 10, 60)],
            branch=COMPANY,
            conversion_percent=100,
        )

        items = clients(result)
        self.assertEqual([item.client_key for item in items], ["79160003001"])
        self.assertTrue(items[0].personal)
        self.assertEqual(len(result.daily.unplaced), 1)
        self.assertIn(REASON_NO_BUDGET, result.daily.unplaced[0][3])

    def test_norm_above_fund_gives_no_candidate(self) -> None:
        result = run_daily(
            [profile(due_visits())],
            [interval("11", 1, 10, 30)],
            branch=COMPANY,
        )

        self.assertEqual(clients(result), [])
        self.assertEqual(result.daily.unplaced[0][0], CLIENT)

    def test_fund_enough_but_no_single_interval_fits(self) -> None:
        # Норматив 60, фонд 80 из двух интервалов по 40: целиком не помещается.
        result = run_daily(
            [profile(due_visits())],
            [interval("11", 1, 10, 40), interval("11", 1, 14, 40)],
            branch=COMPANY,
        )

        self.assertEqual(clients(result), [])
        reason = result.daily.unplaced[0][3]
        self.assertIn(REASON_NO_FIT_INTERVAL, reason)
        self.assertIn("фонд 80", reason)
        self.assertEqual(
            result.diagnostics.candidates_without_window, 1
        )

    def test_unknown_duration_goes_to_clarification_not_queue(self) -> None:
        cat = catalog(timing("11", "101", None), timing("11", "102", 60))

        result = run_daily(
            [profile(due_visits())],
            [interval("11", 1, 10, 120)],
            cat,
            branch=COMPANY,
        )

        self.assertEqual(clients(result), [])
        self.assertIn(
            "неизвестна длительность", result.daily.unplaced[0][3]
        )
        self.assertEqual(
            [item.client_key for item in result.windows[0].to_clarify], [CLIENT]
        )

    def test_one_card_per_client_across_days_and_masters(self) -> None:
        windows = [
            interval("11", 1, 10, 120),
            interval("11", 2, 10, 120),
            interval("22", 1, 10, 120),
        ]

        result = run_daily(
            [profile(due_visits())], windows, full_catalog(), branch=COMPANY
        )

        items = clients(result)
        self.assertEqual(len(items), 1)
        self.assertEqual(result.diagnostics.duplicates_after, 0)
        self.assertTrue(items[0].daily.also)

    def test_personal_client_goes_to_own_master_and_order_is_kept(self) -> None:
        # Клиент персональный у Анны: Борису не предлагается.
        result = run_daily(
            [profile(due_visits())],
            [interval("22", 1, 10, 120)],
            branch=COMPANY,
        )

        self.assertEqual(clients(result), [])

    def test_stage_and_priority_order_is_unchanged(self) -> None:
        from dashboard.who_to_invite import PRIORITY_PERSONAL

        result = run_daily(
            [profile(due_visits())], [interval("11", 1, 10, 120)], branch=COMPANY
        )

        item = clients(result)[0]
        self.assertEqual(item.priority, PRIORITY_PERSONAL)
        self.assertTrue(item.reason)
        self.assertEqual(item.normative_minutes, 60)
        self.assertTrue(item.stage)

    def test_no_exact_single_time_in_card_data(self) -> None:
        result = run_daily(
            [profile(due_visits())], [interval("11", 1, 10, 120)], branch=COMPANY
        )

        card = window_cards(result)[0]
        self.assertEqual(card["start"], at(1, 0))
        self.assertEqual(card["end"], at(2, 0))
        client = card["clients"][0]
        self.assertEqual(client["alternatives"], [])
        self.assertIsNotNone(client["daily"])

    def test_diagnostics_counts(self) -> None:
        windows = [interval("11", 1, 10, 120), interval("22", 1, 10, 60)]

        result = run_daily([profile(due_visits())], windows, branch=COMPANY)

        diagnostics = result.diagnostics
        self.assertEqual(diagnostics.masters, 2)
        self.assertEqual(diagnostics.windows_total, 2)
        self.assertEqual(diagnostics.windows_ready, 2)
        self.assertEqual(diagnostics.candidates, 1)
        self.assertEqual(diagnostics.candidates_with_window, 1)
        self.assertEqual(diagnostics.candidates_without_window, 0)
        self.assertEqual(result.daily.master_days, 2)

    def test_text_views_use_start_variants_not_one_time(self) -> None:
        windows = [
            interval("11", 1, 10, 120),
            interval("11", 1, 15, 120),
        ]
        result = run_daily([profile(due_visits())], windows, branch=COMPANY)
        card = window_cards(result)[0]
        client = card["clients"][0]

        text_card, text_client = daily_text_views(card, client)

        self.assertEqual(text_card["start"], at(1, 10))
        self.assertEqual(
            [item["start"] for item in text_client["alternatives"]], [at(1, 15)]
        )
        # Ничего лишнего: интервал и его конец в тексты не попадают.
        self.assertNotIn("end", text_client["alternatives"][0])

    def test_no_catalog_reason(self) -> None:
        result = build_daily_invites(
            [profile(due_visits())],
            [interval("11", 1, 10, 120)],
            None,
            now=NOW,
            statuses=ACTIVE,
            conversion_percent=20,
            branch=COMPANY,
        )

        self.assertEqual(clients(result), [])
        self.assertEqual(result.daily.unplaced[0][3], "нет каталога таймингов")

    def test_past_window_is_not_in_fund(self) -> None:
        result = run_daily(
            [profile(due_visits())], [interval("11", 0, 8, 60)], branch=COMPANY
        )

        self.assertEqual(clients(result), [])
        self.assertEqual(result.daily.master_days, 0)


def key_at(staff: str, moment: datetime, client: str = CLIENT, category: str = "Парикмахерский зал") -> str:
    return mark_key(staff, moment.isoformat(), client, category, company_id=COMPANY)


def call(key: str, code: str) -> CallResult:
    return CallResult(
        key=key,
        result=code,
        recorded_at=NOW,
        company_id=COMPANY,
        reminder_at=NOW if code == RESULT_CALLBACK_LATER else None,
    )


class PauseWindowTests(unittest.TestCase):
    """Дата возврата в очередь: пауза считается по дате контакта.

    Сами правила (кто исключён и почему) живут в `dashboard/contact_store.py`
    и проверяются в `tests/test_contact_store.py`; здесь только арифметика
    даты, по которой очередь снова видит клиента.
    """

    def test_pause_ends_after_21_days(self) -> None:
        processed = datetime(2026, 12, 2, 10, 0, tzinfo=TZ)

        self.assertEqual(pause_until_day(processed), date(2026, 12, 23))
        self.assertEqual(pause_until_day(processed, days=30), date(2027, 1, 1))


class MessageTimeTests(unittest.TestCase):
    """Правила времени: сегодня не раньше 12:00, завтра и послезавтра — 10:00."""

    def test_earliest_start_depends_on_window_day(self) -> None:
        morning = datetime(2026, 11, 10, 9, 30, tzinfo=TZ)
        late = datetime(2026, 11, 10, 13, 5, tzinfo=TZ)

        self.assertEqual(earliest_start(morning), datetime(2026, 11, 10, 12, 0, tzinfo=TZ))
        self.assertEqual(earliest_start(late), datetime(2026, 11, 10, 13, 15, tzinfo=TZ))
        self.assertEqual(
            earliest_start(morning, date(2026, 11, 11)),
            datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
        )
        self.assertEqual(
            earliest_start(morning, date(2026, 11, 12)),
            datetime(2026, 11, 12, 10, 0, tzinfo=TZ),
        )

    def test_start_variants_follow_day_rules(self) -> None:
        # Завтра окно начинается в 09:00 — в сообщение попадает 10:00.
        windows = [interval("11", 1, 9, 120)]

        result = run_daily([profile(due_visits())], windows, branch=COMPANY)

        daily = clients(result)[0].daily
        self.assertEqual([f"{item:%H:%M}" for item in daily.starts], ["10:00"])
        self.assertEqual(daily.fitting_text, ("10:00–11:00",))

    def test_same_masters_alternative_is_not_duplicated(self) -> None:
        # Клиент персональный: чужих мастеров в вариантах нет, а окна его
        # мастера повторно не ищутся.
        windows = [interval("11", 1, 10, 120), interval("22", 1, 10, 120)]

        result = run_daily([profile(due_visits())], windows, branch=COMPANY)

        daily = clients(result)[0].daily
        self.assertEqual(daily.alternatives, ())
        self.assertEqual([f"{item:%H:%M}" for item in daily.starts], ["10:00"])

    def test_normal_client_gets_up_to_two_other_master_windows(self) -> None:
        # Обычный клиент: основное окно остаётся, добавляются до двух реальных
        # окон других мастеров того же направления — максимум три варианта.
        windows = [
            interval("11", 1, 10, 120),
            interval("22", 1, 14, 120),
            interval("33", 1, 16, 120),
        ]

        result = run_daily(
            [profile(mixed_visits(CLIENT))], windows, branch=COMPANY
        )

        item = clients(result)[0]
        self.assertFalse(item.personal)
        self.assertEqual(len(item.daily.alternatives), 2)
        starts = [moment for moment, *_ in item.daily.variants]
        self.assertEqual(len(starts), 3)
        # Основное окно повторно не ищется.
        self.assertEqual(len(starts), len(set(starts)))

    DAY = at(1, 0)

    def target(self, staff: str = "11", client: str = CLIENT):
        return (staff, self.DAY, client, "Парикмахерский зал")

    def test_old_window_mark_is_visible_under_day_key(self) -> None:
        old = key_at("11", at(1, 10, 30))
        marks = {old: "2026-11-10T12:00:00+03:00"}

        view = overlay_day_entries(marks, [self.target()], COMPANY)

        self.assertIn(key_at("11", self.DAY), view)
        self.assertEqual(view[key_at("11", self.DAY)], marks[old])
        # Исходный словарь и ключи не меняются.
        self.assertEqual(list(marks), [old])

    def test_other_master_day_or_client_does_not_match(self) -> None:
        marks = {
            key_at("22", at(1, 10)): "x",
            key_at("11", at(2, 10)): "x",
            key_at("11", at(1, 10), client="79160000009"): "x",
        }

        view = overlay_day_entries(marks, [self.target()], COMPANY)

        self.assertNotIn(key_at("11", self.DAY), view)

    def test_other_branch_is_ignored(self) -> None:
        foreign = mark_key(
            "11", at(1, 10).isoformat(), CLIENT, "Парикмахерский зал", company_id="999"
        )

        view = overlay_day_entries({foreign: "x"}, [self.target()], COMPANY)

        self.assertNotIn(key_at("11", self.DAY), view)

    def test_existing_day_entry_wins(self) -> None:
        day_key = key_at("11", self.DAY)
        marks = {day_key: "new", key_at("11", at(1, 10)): "old"}

        view = overlay_day_entries(marks, [self.target()], COMPANY)

        self.assertEqual(view[day_key], "new")

    def test_result_wins_over_callback_for_same_day(self) -> None:
        results = {
            key_at("11", at(1, 9)): call(key_at("11", at(1, 9)), RESULT_CALLBACK_LATER),
            key_at("11", at(1, 15)): call(key_at("11", at(1, 15)), RESULT_BOOKED),
        }

        view = overlay_day_entries(results, [self.target()], COMPANY)

        self.assertEqual(view[key_at("11", self.DAY)].result, RESULT_BOOKED)

    def test_closed_keys_exclude_callback(self) -> None:
        results = {
            "a": call("a", RESULT_BOOKED),
            "b": call("b", RESULT_RESCHEDULED),
            "c": call("c", RESULT_REFUSED),
            "d": call("d", RESULT_CALLBACK_LATER),
        }

        self.assertEqual(closed_keys(results), {"a", "b", "c"})

    def test_same_day_keys_for_undo(self) -> None:
        day_key = key_at("11", self.DAY)
        old = key_at("11", at(1, 10))
        elsewhere = key_at("22", at(1, 10))
        next_day = key_at("11", at(2, 10))

        found = same_day_keys([old, elsewhere, next_day, day_key], day_key)

        self.assertEqual(sorted(found), sorted([day_key, old]))

    def test_exact_window_key_is_not_widened(self) -> None:
        old = key_at("11", at(1, 10))
        other = key_at("11", at(1, 15))

        self.assertEqual(same_day_keys([old, other], old), [old])


class WindowTextTests(unittest.TestCase):
    """Очередь дня не назначает время: «00:00» в текстах быть не должно."""

    DAY = date(2026, 11, 10)
    WINDOW_DAY = date(2026, 11, 11)

    def result(self, windows=None):
        return run_daily(
            [profile(due_visits())],
            windows or [interval("11", 1, 10, 120)],
            branch=COMPANY,
        )

    def rows(self, result, **kwargs):
        params = dict(
            result=result,
            day=self.DAY,
            company_id=COMPANY,
            rules=rules(),
            days=(self.WINDOW_DAY,),
            now=NOW,
        )
        params.update(kwargs)
        return build_call_rows(**params)

    def test_window_column_shows_day_queue(self) -> None:
        rows = self.rows(self.result())

        self.assertTrue(rows)
        self.assertEqual(rows[0].window_text, "11.11.2026 (на день)")

    def test_message_has_real_time_and_no_midnight(self) -> None:
        rows = self.rows(self.result())

        message = rows[0].message
        self.assertNotIn("00:00", message)
        self.assertIn("11.11 в 10:00", message)

    def test_file_and_screen_build_same_message(self) -> None:
        result = self.result()
        card = window_cards(result)[0]
        client = card["clients"][0]
        text_card, text_client = daily_text_views(card, client)
        recommendation = recommendation_for_card(
            rules=rules(),
            client=text_client,
            card=text_card,
            window_day=self.WINDOW_DAY,
            today=self.WINDOW_DAY,
            load_percent=None,
        )

        expected = build_admin_task(
            text_client, text_card, recommendation, now=NOW
        ).text

        self.assertEqual(self.rows(result)[0].message, expected)

    def test_file_row_matches_queue_of_the_screen(self) -> None:
        result = self.result()
        rows = self.rows(result)
        cards = queue_rows(result, days=(self.WINDOW_DAY,))

        self.assertEqual(len(rows), len(cards))
        for row, (card, client) in zip(rows, cards):
            self.assertEqual(row.client_key, client["client_key"])
            self.assertEqual(row.category, client["category"])
            self.assertEqual(row.staff_id, card["staff_id"])
            self.assertEqual(row.window_start.date(), self.WINDOW_DAY)


if __name__ == "__main__":
    unittest.main()
