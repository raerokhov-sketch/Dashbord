from __future__ import annotations

import os
import unittest
from datetime import date, datetime, timedelta, timezone

from dashboard.candidate_queue import (
    OFFER_CROSS_HALL,
    OFFER_REMINDER,
    OFFER_RETURN,
    Candidate,
)
from dashboard.client_profiles import (
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STAFF_UNKNOWN,
)
from dashboard.offer_eligibility import (
    BLOCKED_CROSS_BEFORE_RETURN,
    BLOCKED_DO_NOT_DISTURB,
    BLOCKED_NO_MEDIAN,
    BLOCKED_NOT_DUE,
    BLOCKED_RECENT_CONTACT,
    BLOCKED_REFUSED,
    BLOCKED_UNKNOWN_MASTER,
    DEFAULT_RECONTACT_COOLDOWN_DAYS,
    RECONTACT_COOLDOWN_ENV,
    ClientContactState,
    ContactEvent,
    EligibilityConfig,
    EligibilityConfigError,
    EligibilityContext,
    build_contact_state,
    check_contact_allowed,
    check_dismissed_master,
    direction_due,
    eligible_filter,
    evaluate_candidate,
    recontact_cooldown_from_env,
)

COMPANY = "78021"
OTHER_COMPANY = "78022"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
NOW = datetime(2026, 11, 1, 9, 0, tzinfo=TZ)
CATEGORY = "Парикмахерский зал"


def candidate(
    *,
    client_key: str = "79160000001",
    staff_id: str = "11",
    cross_hall: bool = False,
    offer_type: str = OFFER_REMINDER,
    replacement_required: bool = False,
    former_master: str = "",
    day: date = DAY,
) -> Candidate:
    return Candidate(
        client_key=client_key,
        client_name="Ольга",
        category=CATEGORY,
        day=day,
        staff_id=staff_id,
        staff_name="Анна",
        priority=3,
        reasons=("Подошёл срок",),
        offer_type=offer_type,
        cross_hall=cross_hall,
        replacement_required=replacement_required,
        former_master=former_master,
    )


def days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


class CooldownConfigTests(unittest.TestCase):
    def test_default_is_21(self) -> None:
        os.environ.pop(RECONTACT_COOLDOWN_ENV, None)
        self.assertEqual(DEFAULT_RECONTACT_COOLDOWN_DAYS, 21)
        self.assertEqual(recontact_cooldown_from_env(), 21)

    def test_env_value_is_read(self) -> None:
        os.environ[RECONTACT_COOLDOWN_ENV] = "30"
        try:
            self.assertEqual(recontact_cooldown_from_env(), 30)
            self.assertEqual(recontact_cooldown_from_env("7"), 7)
        finally:
            os.environ.pop(RECONTACT_COOLDOWN_ENV, None)

    def test_invalid_value_is_rejected(self) -> None:
        for bad in ("abc", "-1", "3651"):
            with self.subTest(bad=bad):
                with self.assertRaises(EligibilityConfigError):
                    recontact_cooldown_from_env(bad)

    def test_config_from_env(self) -> None:
        config = EligibilityConfig.from_env({RECONTACT_COOLDOWN_ENV: "14"})
        self.assertEqual(config.recontact_cooldown_days, 14)


class DoNotDisturbTests(unittest.TestCase):
    def test_contact_prohibited_blocks_everything(self) -> None:
        state = build_contact_state(
            events=[
                {
                    "company_id": COMPANY,
                    "client_id": "79160000001",
                    "event_type": "contact_prohibited",
                    "created_at": days_ago(200).isoformat(),
                }
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        decision = check_contact_allowed(state, now=NOW)

        self.assertTrue(state.do_not_disturb)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_DO_NOT_DISTURB)

    def test_contact_allowed_lifts_the_ban(self) -> None:
        state = build_contact_state(
            events=[
                {
                    "client_id": "79160000001",
                    "event_type": "contact_prohibited",
                    "created_at": days_ago(100).isoformat(),
                },
                {
                    "client_id": "79160000001",
                    "event_type": "contact_allowed",
                    "created_at": days_ago(50).isoformat(),
                },
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        self.assertFalse(state.do_not_disturb)
        self.assertTrue(check_contact_allowed(state, now=NOW).allowed)

    def test_refused_blocks_contact(self) -> None:
        state = build_contact_state(
            call_results=[
                {
                    "company_id": COMPANY,
                    "client_key": "79160000001",
                    "result": "refused",
                    "recorded_at": days_ago(5).isoformat(),
                }
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        decision = check_contact_allowed(state, now=NOW)

        self.assertTrue(state.refused)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_REFUSED)


class CooldownBoundaryTests(unittest.TestCase):
    def _state(self, days: float) -> ClientContactState:
        return ClientContactState(last_contact_at=days_ago(days))

    def test_twenty_days_is_blocked(self) -> None:
        decision = check_contact_allowed(self._state(20), now=NOW)
        self.assertFalse(decision.allowed)
        self.assertIn("21", decision.reason)

    def test_exactly_21_days_is_allowed(self) -> None:
        decision = check_contact_allowed(self._state(21), now=NOW)
        self.assertTrue(decision.allowed)

    def test_twenty_two_days_is_allowed(self) -> None:
        self.assertTrue(check_contact_allowed(self._state(22), now=NOW).allowed)

    def test_custom_cooldown_changes_boundary(self) -> None:
        config = EligibilityConfig(recontact_cooldown_days=7)
        self.assertFalse(
            check_contact_allowed(self._state(5), now=NOW, config=config).allowed
        )
        self.assertTrue(
            check_contact_allowed(self._state(7), now=NOW, config=config).allowed
        )

    def test_callback_later_is_not_negative_but_waits_21_days(self) -> None:
        state = build_contact_state(
            call_results=[
                {
                    "company_id": COMPANY,
                    "client_key": "79160000001",
                    "result": "callback_later",
                    "recorded_at": days_ago(10).isoformat(),
                }
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        self.assertFalse(state.refused)
        self.assertFalse(state.do_not_disturb)
        self.assertFalse(state.events[0].is_negative)
        decision = check_contact_allowed(state, now=NOW)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.kind, "cooldown")

    def test_booked_and_rescheduled_are_positive(self) -> None:
        for kind in ("booked", "rescheduled"):
            with self.subTest(kind=kind):
                state = build_contact_state(
                    call_results=[
                        {
                            "company_id": COMPANY,
                            "client_key": "79160000001",
                            "result": kind,
                            "recorded_at": days_ago(30).isoformat(),
                        }
                    ],
                    client_key="79160000001",
                    company_id=COMPANY,
                )
                self.assertTrue(state.events[0].is_negative is False)
                self.assertTrue(check_contact_allowed(state, now=NOW).allowed)

    def test_invitation_event_starts_cooldown(self) -> None:
        state = build_contact_state(
            events=[
                {
                    "company_id": COMPANY,
                    "client_id": "79160000001",
                    "event_type": "invitation",
                    "service_group": "Стрижки",
                    "created_at": days_ago(3).isoformat(),
                }
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        self.assertFalse(check_contact_allowed(state, now=NOW).allowed)

    def test_hint_does_not_create_a_contact(self) -> None:
        # Подсказка/черновик событием не считается: истории нет — контакт можно.
        state = build_contact_state(client_key="79160000001", company_id=COMPANY)

        self.assertEqual(state.events, ())
        self.assertIsNone(state.last_contact_at)
        self.assertTrue(check_contact_allowed(state, now=NOW).allowed)

    def test_other_company_events_are_ignored(self) -> None:
        state = build_contact_state(
            call_results=[
                {
                    "company_id": OTHER_COMPANY,
                    "client_key": "79160000001",
                    "result": "refused",
                    "recorded_at": days_ago(1).isoformat(),
                }
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        self.assertFalse(state.refused)
        self.assertTrue(check_contact_allowed(state, now=NOW).allowed)

    def test_other_client_events_are_ignored(self) -> None:
        state = build_contact_state(
            call_results=[
                {
                    "company_id": COMPANY,
                    "client_key": "79999999999",
                    "result": "refused",
                    "recorded_at": days_ago(1).isoformat(),
                }
            ],
            client_key="79160000001",
            company_id=COMPANY,
        )

        self.assertTrue(check_contact_allowed(state, now=NOW).allowed)


class DirectionDueTests(unittest.TestCase):
    def test_due_by_median_is_allowed(self) -> None:
        decision = direction_due(
            candidate(),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=35),
            visit_count=5,
        )

        self.assertTrue(decision.allowed)

    def test_not_due_is_blocked(self) -> None:
        decision = direction_due(
            candidate(),
            median_interval_days=60.0,
            last_visit=DAY - timedelta(days=5),
            visit_count=5,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_NOT_DUE)

    def test_lead_days_is_applied(self) -> None:
        # Медиана 30, визит 27 дней назад: срок через 3 дня. При lead_days=5
        # уже можно предлагать.
        decision = direction_due(
            candidate(),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=27),
            visit_count=5,
            config=EligibilityConfig(lead_days=5),
        )

        self.assertTrue(decision.allowed)

    def test_no_median_is_not_invented(self) -> None:
        decision = direction_due(
            candidate(), median_interval_days=None, last_visit=DAY, visit_count=9
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_NO_MEDIAN)

    def test_no_fixed_60_days(self) -> None:
        # Медиана 60 при визите 20 дней назад — срок ещё не подошёл,
        # подстановки «60 дней» нет.
        decision = direction_due(
            candidate(),
            median_interval_days=60.0,
            last_visit=DAY - timedelta(days=20),
            visit_count=5,
            config=EligibilityConfig(lead_days=0),
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_NOT_DUE)

    def test_too_few_visits_is_no_median(self) -> None:
        decision = direction_due(
            candidate(),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=60),
            visit_count=2,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_NO_MEDIAN)


class DismissedMasterTests(unittest.TestCase):
    def test_cross_hall_blocked_before_return(self) -> None:
        decision = check_dismissed_master(
            candidate(
                cross_hall=True,
                offer_type=OFFER_CROSS_HALL,
                replacement_required=True,
                former_master="Галина",
            ),
            master_status=STAFF_ACTIVE,
            replacement_decided=False,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_CROSS_BEFORE_RETURN)

    def test_cross_hall_allowed_after_return(self) -> None:
        decision = check_dismissed_master(
            candidate(cross_hall=True, offer_type=OFFER_CROSS_HALL),
            master_status=STAFF_ACTIVE,
            replacement_decided=True,
        )

        self.assertTrue(decision.allowed)

    def test_unknown_master_blocks_cross_hall(self) -> None:
        decision = check_dismissed_master(
            candidate(cross_hall=True, offer_type=OFFER_CROSS_HALL),
            master_status=STAFF_UNKNOWN,
            replacement_decided=True,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_UNKNOWN_MASTER)

    def test_unknown_master_does_not_exclude_client(self) -> None:
        # Основное предложение (не кросс-зал) при UNKNOWN разрешено.
        decision = check_dismissed_master(
            candidate(cross_hall=False, offer_type=OFFER_RETURN),
            master_status=STAFF_UNKNOWN,
            replacement_decided=False,
        )

        self.assertTrue(decision.allowed)

    def test_dismissed_master_blocks_cross_hall(self) -> None:
        decision = check_dismissed_master(
            candidate(cross_hall=True, offer_type=OFFER_CROSS_HALL),
            master_status=STAFF_DISMISSED,
            replacement_decided=True,
        )

        self.assertFalse(decision.allowed)


class EvaluateCandidateTests(unittest.TestCase):
    def test_do_not_disturb_beats_due(self) -> None:
        decision = evaluate_candidate(
            candidate(),
            contacts=ClientContactState(do_not_disturb=True),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=60),
            visit_count=5,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, BLOCKED_DO_NOT_DISTURB)

    def test_cooldown_beats_due(self) -> None:
        decision = evaluate_candidate(
            candidate(),
            contacts=ClientContactState(last_contact_at=days_ago(5)),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=60),
            visit_count=5,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.kind, "cooldown")

    def test_all_rules_pass(self) -> None:
        decision = evaluate_candidate(
            candidate(),
            contacts=ClientContactState(last_contact_at=days_ago(30)),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=40),
            visit_count=5,
        )

        self.assertTrue(decision.allowed)

    def test_median_and_cooldown_are_independent(self) -> None:
        # Срок подошёл, но контакт был 3 дня назад — запрещено контактом.
        blocked = evaluate_candidate(
            candidate(),
            contacts=ClientContactState(last_contact_at=days_ago(3)),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=40),
            visit_count=5,
        )
        # Контакт был 30 дней назад, но срок не подошёл — запрещено медианой.
        not_due = evaluate_candidate(
            candidate(),
            contacts=ClientContactState(last_contact_at=days_ago(30)),
            context=EligibilityContext(now=NOW),
            median_interval_days=60.0,
            last_visit=DAY - timedelta(days=5),
            visit_count=5,
        )

        self.assertEqual(blocked.kind, "cooldown")
        self.assertEqual(not_due.reason, BLOCKED_NOT_DUE)


class EligibleFilterTests(unittest.TestCase):
    def test_filter_uses_contact_state_and_median(self) -> None:
        def contacts_for(_key: str) -> ClientContactState:
            return ClientContactState()

        class _Category:
            category = CATEGORY
            median_interval_days = 30.0
            last_visit = DAY - timedelta(days=60)
            visit_count = 5

        class _Profile:
            categories = (_Category(),)

        result = eligible_filter(
            contacts_for=contacts_for,
            context=EligibilityContext(now=NOW),
            profiles={"79160000001": _Profile()},
        )

        self.assertTrue(result(candidate()))

    def test_filter_blocks_do_not_disturb(self) -> None:
        result = eligible_filter(
            contacts_for=lambda _key: ClientContactState(do_not_disturb=True),
            context=EligibilityContext(now=NOW),
        )

        self.assertFalse(result(candidate()))

    def test_filter_blocks_when_no_profile_median(self) -> None:
        result = eligible_filter(
            contacts_for=lambda _key: ClientContactState(),
            context=EligibilityContext(now=NOW),
            profiles={},
        )

        self.assertFalse(result(candidate()))


class ReadOnlyTests(unittest.TestCase):
    def test_contact_state_is_immutable(self) -> None:
        event = ContactEvent(kind="refused", at=days_ago(1))
        state = build_contact_state(events=[event], client_key="79160000001")

        with self.assertRaises(Exception):
            state.refused = True  # type: ignore[misc]

    def test_events_are_sorted_by_time(self) -> None:
        state = build_contact_state(
            events=[
                {
                    "client_id": "79160000001",
                    "event_type": "invitation",
                    "created_at": days_ago(40).isoformat(),
                },
                {
                    "client_id": "79160000001",
                    "event_type": "refused",
                    "created_at": days_ago(2).isoformat(),
                },
            ],
            client_key="79160000001",
        )

        self.assertEqual(
            [item.kind for item in state.events], ["invitation", "refused"]
        )
        self.assertTrue(state.refused)


if __name__ == "__main__":
    unittest.main()
