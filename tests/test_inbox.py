"""Whose turn a change is (``foreman/inbox.py``): the real case of 29 cards, and each way the number could lie."""
import unittest

import tests_support  # noqa: F401  (puts plugin/ on sys.path)
from foreman import inbox

NOW = 1_800_000_000.0
A, B = "a" * 40, "b" * 40


def card(ref, kind="pr", stage="review", gate="pass", review="pending", head=A, repo="acme/shop", **more):
    target = {"kind": kind, "number": ref if kind == "pr" else None, "branch": "feat/%s" % ref}
    return dict({"id": "%s#%s:%s" % (repo, kind, ref), "repo": repo, "target": target, "stage": stage, "head": head, "events": [],
                 "stages": [{"name": "gate", "status": gate}, {"name": "review", "status": review}]}, **more)


def github(state="OPEN", head=A, base="main", draft=False, mergeable="MERGEABLE", ci="CI passing"):
    return {"state": state, "head": head, "base": base, "draft": draft, "mergeable": mergeable, "ci": ci, "at": NOW - 60}


def evidence(status="pass", head=A, base="main", until=None):
    return {"head": head, "base": base, "status": status, "detail": "", "until": until, "at": NOW - 60}


def ready(ref, **more):
    return card(ref, github=github(), evidence=evidence(), **more)


ANSWERED = {"acme/shop": {"at": NOW - 120, "why": None}}


class WhoseTurn(unittest.TestCase):
    def why(self, item, asked=False):
        return inbox.place(item, NOW, asked)

    def test_a_ready_pull_request_is_the_persons_though_nobody_asked(self):
        self.assertEqual(self.why(ready(1)), ("yours", "ready"))

    def test_failing_ci_is_shown_and_does_not_decide(self):
        self.assertEqual(self.why(card(1, github=github(ci="CI failing (1 of 1)"), evidence=evidence()))[0], "yours")

    def test_what_github_is_still_working_out_does_not_take_it_off_the_list(self):
        self.assertEqual(self.why(card(1, github=github(mergeable="UNKNOWN"), evidence=evidence()))[0], "yours")

    def test_a_question_that_ended_leaves_nothing_waiting(self):
        item = card(58, stage="awaiting_owner", review="error", github=github("CLOSED"))
        self.assertEqual(self.why(item), ("history", "closed"))
        self.assertEqual(self.why(dict(item, github=github(draft=True))), ("moving", "draft"))

    def test_a_question_open_now_is_the_persons_whatever_else_it_is(self):
        self.assertEqual(self.why(card(1, gate="fail", github=github(draft=True)), asked=True), ("yours", "question"))

    def test_another_commit_or_base_is_not_ready_until_it_is_read(self):
        for item in (card(1, github=github(head=B), evidence=evidence()), card(1, github=github(base="next"), evidence=evidence())):
            self.assertEqual(self.why(item), ("moving", "not_inspected"))

    def test_a_pass_that_was_only_of_a_part_says_nothing(self):
        self.assertEqual(self.why(card(1, gate="pass", github=github())), ("moving", "not_inspected"))

    def test_a_pass_that_leaned_on_an_exception_ends_with_it(self):
        self.assertEqual(self.why(card(1, github=github(), evidence=evidence(until=NOW + 1)))[0], "yours")
        self.assertEqual(self.why(card(1, github=github(), evidence=evidence(until=NOW - 1))), ("moving", "not_inspected"))

    def test_what_stops_it_is_the_agents_turn(self):
        self.assertEqual(self.why(card(1, github=github(), evidence=evidence("fail"))), ("blocked", "gate"))
        self.assertEqual(self.why(card(1, review="fail", github=github(), evidence=evidence())), ("blocked", "review"))
        self.assertEqual(self.why(card(1, github=github(mergeable="CONFLICTING"), evidence=evidence())), ("blocked", "conflicts"))

    def test_a_review_of_another_commit_does_not_block_this_one(self):
        self.assertEqual(self.why(card(1, review="fail", head=B, github=github(), evidence=evidence())), ("yours", "ready"))

    def test_rejected_without_closing_is_the_agents_until_it_moves(self):
        self.assertEqual(self.why(card(1, stage="rejected", github=github(), evidence=evidence())), ("blocked", "rejected"))
        self.assertEqual(self.why(card(1, stage="rejected", head=B, github=github(), evidence=evidence())), ("yours", "ready"))
        self.assertEqual(self.why(card(1, stage="rejected", github=github("CLOSED"))), ("history", "closed"))
        self.assertEqual(self.why(card(1, stage="rejected")), ("history", "rejected"))

    def test_a_reopened_one_comes_back_and_a_merged_one_does_not(self):
        self.assertEqual(self.why(ready(1, stage="rejected", head=B))[0], "yours")
        self.assertEqual(self.why(ready(1, stage="merged")), ("history", "merged"))  # GitHub's answer was from before the merge

    def test_a_branch_never_waits_unless_the_agent_is_stuck(self):
        self.assertEqual(self.why(card("x", "branch", stage="ready", review="pass")), ("moving", "branch"))
        self.assertEqual(self.why(card("x", "branch", stage="gate", gate="fail")), ("blocked", "gate"))
        self.assertEqual(self.why(card("x", "branch", stage="bounced", review="fail", stuck={"head": A, "why": "3 bounces"})), ("yours", "stuck"))
        self.assertEqual(self.why(card("x", "branch", stage="bounced", review="fail", stuck={"head": B})), ("blocked", "review"))
        self.assertEqual(self.why(card("x", "branch", gone=True)), ("history", "gone"))

    def test_without_github_a_pull_request_is_not_called_ready(self):
        self.assertEqual(self.why(card(1, evidence=evidence())), ("moving", "not_checked"))

    def test_damaged_cards_do_not_raise_and_never_count(self):
        self.assertEqual(inbox.inbox([card([1])], questions=[("acme/shop", [1])], now=NOW)["total"], 0)
        for item in ({"id": "x"}, card(1, github="OPEN", evidence=[1], later=3), card(1, github={"state": 1, "head": 2}, evidence={"head": {}})):
            self.assertNotEqual(inbox.place(item, NOW)[0], "yours")
        self.assertEqual(inbox.inbox([None, 3, {"id": 4}], now=NOW)["total"], 0)


class TheNumber(unittest.TestCase):
    def test_not_now_takes_it_off_the_number_until_it_changes(self):
        put = ready(1, later={"head": A, "base": "main", "at": NOW})
        box = inbox.inbox([put, ready(2)], repos=ANSWERED, now=NOW)
        self.assertEqual((box["total"], box["counts"]["later"], box["rows"][put["id"]]["later"]), (1, 1, True))
        moved = dict(put, github=github(head=B), evidence=evidence(head=B))
        self.assertEqual(inbox.inbox([moved], repos=ANSWERED, now=NOW)["total"], 1)
        self.assertEqual(inbox.inbox([put], questions=[("Acme/Shop", 1)], repos=ANSWERED, now=NOW)["total"], 1)

    def test_a_merge_question_and_its_change_are_one_decision(self):
        self.assertEqual(inbox.inbox([ready(1)], questions=[("acme/shop", 1)], repos=ANSWERED, now=NOW)["total"], 1)

    def test_exceptions_and_other_questions_count(self):
        self.assertEqual(inbox.inbox([], asks=2, choices=1, now=NOW)["total"], 3)

    def test_history_never_counts_however_long(self):
        box = inbox.inbox([card(i, stage="merged") for i in range(200)], repos={}, now=NOW)
        self.assertEqual((box["total"], box["certain"], inbox.sentence(box, NOW)), (0, True, "Nothing needs your decision"))

    def test_every_card_counts_past_what_a_list_shows(self):
        self.assertEqual(inbox.inbox([ready(i) for i in range(1, 202)], repos=ANSWERED, now=NOW)["total"], 201)

    def test_a_zero_says_what_it_does_not_know(self):
        moving = card("x", "branch")
        for box in (inbox.inbox([moving], now=NOW), inbox.inbox([moving], repos={"acme/shop": {"at": NOW, "why": "no network"}}, now=NOW),
                    inbox.inbox([card(1, github=github())], repos=ANSWERED, now=NOW), inbox.inbox([], now=NOW, problem="unreadable")):
            self.assertEqual((box["total"], box["certain"]), (0, False))
            self.assertNotRegex(inbox.sentence(box, NOW), r"^Nothing needs your decision( ·|$)")
        sure = inbox.inbox([moving], repos=ANSWERED, now=NOW)
        self.assertEqual(inbox.sentence(sure, NOW), "Nothing needs your decision · checked 2 min ago")
        self.assertTrue(inbox.inbox([card("x", "branch", repo="local/shop")], now=NOW)["certain"])  # no remote, nothing to ask

    def test_a_pull_request_the_gate_has_a_question_about_is_not_a_plain_zero(self):
        held = card(1, github=github(), evidence=evidence("pending"))
        box = inbox.inbox([held], repos=ANSWERED, now=NOW)
        self.assertEqual((box["total"], box["held"], box["certain"]), (0, 1, False))
        self.assertIn("1 with something the gate could not settle", inbox.sentence(box, NOW))
        self.assertEqual(inbox.inbox([held], asks=1, repos=ANSWERED, now=NOW)["held"], 0)  # its exception waits, and counts

    def test_a_repository_with_no_card_yet_that_did_not_answer_is_not_a_plain_zero(self):
        box = inbox.inbox([], repos={"acme/shop": {"at": None, "why": "no network"}, "acme/ok": {"at": NOW, "why": None}}, now=NOW)
        self.assertEqual((box["certain"], box["unchecked"]), (False, [{"repo": "acme/shop", "why": "no network", "missing": False}]))
        same = inbox.inbox([card("x", "branch", repo="Acme/Shop")], repos={"Acme/Shop": {"at": NOW}, "acme/shop": {"why": "old"}}, now=NOW)
        self.assertEqual(same["unchecked"], [])  # one repository, however its name is written

    def test_the_real_case(self):
        """29 cards of one machine (names replaced): one was shown as the person's, and it was not; four were, and were not shown."""
        g, t = "acme/shop", "acme/demo"
        items = [card(i, stage="merged") for i in range(200, 212)] + [card(18, repo=t, stage="merged")]
        items += [card(58, stage="awaiting_owner", review="error", github=github("CLOSED")),
                  card(70, github=github("CLOSED")), card(127, github=github("CLOSED"))]
        items += [ready(n) for n in (98, 99, 120)] + [card(128, github=github(ci="CI failing (1 of 1)"), evidence=evidence())]
        items += [card(n, github=github(mergeable="CONFLICTING"), evidence=evidence()) for n in (91, 105)]
        items += [card(118, github=github(draft=True, mergeable="CONFLICTING"), evidence=evidence())]
        items += [card("digest", "branch", stage="gate", gate="fail"), card("one", "branch"), card("two", "branch")]
        items += [card("main", "branch", stage="gate", gate="fail", repo="local/off"), card("main", "branch", stage="gate", gate="fail", repo=t),
                  card(4, repo=t, review="fail", github=github(), evidence=evidence())]
        self.assertEqual(len(items), 29)
        box = inbox.inbox(items, repos={g: {"at": NOW - 60}, t: {"at": NOW - 60}}, now=NOW)
        self.assertEqual(sorted(i for i, r in box["rows"].items() if r["view"] == "yours"), ["%s#pr:%d" % (g, n) for n in (120, 128, 98, 99)])
        self.assertEqual((box["total"], box["certain"]), (4, True))
        self.assertEqual(box["counts"], {"yours": 4, "blocked": 6, "moving": 3, "history": 16, "later": 0, "trials": 0})  # the demos' three blocked, one merged
        self.assertEqual(inbox.sentence(box, NOW), "4 things need your decision · checked 1 min ago")


if __name__ == "__main__":
    unittest.main()
