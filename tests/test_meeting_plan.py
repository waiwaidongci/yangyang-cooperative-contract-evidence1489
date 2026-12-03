from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError


class MeetingCase(unittest.TestCase):
    def setUp(self):
        location = TemporaryDirectory()
        self.addCleanup(location.cleanup)
        self.path = Path(location.name) / "meeting.db"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.stamp = 600000
        self.call("grant-desk", {"desk": "operator", "revision": 1, "allow": ["field"], "deny": []})

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def clause(self, source, supplier, amount, priority=0, audience="field", version=1):
        return {"source": source, "version": version, "caption": source, "effective": 0,
                "expires": 750000, "audience": audience,
                "details": {"supplier": supplier, "kind": "termination", "unit": "days",
                            "amount": amount, "starts": "2026-09-01", "ends": "2027-01-01",
                            "section": source, "priority": priority}}

    def publish(self, *sources):
        for source in sources:
            self.call("publish-source", source)

    def open(self, agreements, capacity=3, candidates=("lark", "mink"), meeting="m1", **patch):
        data = {"desk": "operator", "meeting": meeting, "capacity": capacity,
                "as_of": "2026-10-20", "candidates": list(candidates), "at": self.stamp,
                "agreements": agreements}
        return self.call("open-meeting", data | patch)

    def recommend(self, recommendation="r1", meeting="m1", at=None):
        return self.call("recommend-meeting", {"desk": "operator", "meeting": meeting,
                                               "recommendation": recommendation,
                                               "at": self.stamp if at is None else at})

    def sign(self, recommendation="r1", meeting="m1", at=None):
        return self.call("sign-meeting", {"desk": "operator", "meeting": meeting,
                                          "recommendation": recommendation,
                                          "at": self.stamp if at is None else at})

    def ratify(self, outcome, agreement="addendum-a", meeting="m1", at=None):
        return self.call("ratify-agreement", {"desk": "operator", "meeting": meeting,
                                              "agreement": agreement, "outcome": outcome,
                                              "at": self.stamp if at is None else at})

    def read(self, meeting="m1", desk="operator", at=None):
        return self.call("read-meeting", {"desk": desk, "meeting": meeting,
                                          "at": self.stamp if at is None else at})

    def assertStatus(self, status, action, data):
        with self.assertRaises(ServiceError) as error:
            self.call(action, data)
        self.assertEqual(error.exception.status, status)
        return error.exception

    def seed_two_outcomes(self, capacity=3):
        # lark is shortest when the pending agreement fails, mink when it stands.
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("add-mink", "mink", "20"))
        self.open([{"agreement": "addendum-a", "sources": ["add-mink"]}], capacity=capacity)


class Coverage(MeetingCase):
    def test_minimal_set_covers_every_pending_outcome(self):
        self.seed_two_outcomes()
        result = self.recommend()
        self.assertEqual(result["state"], "open")
        self.assertEqual(result["suppliers"], ["lark", "mink"])
        winners = {(tuple(item["suppliers"]), item["terms"]["amount"]) for item in result["basis"]["winners"]}
        self.assertEqual(winners, {(("lark",), "30"), (("mink",), "20")})
        self.assertEqual(result["basis"]["scenarios"], 2)

    def test_single_supplier_when_agreement_does_not_change_winner(self):
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("add-lark", "lark", "25", priority=1))
        self.open([{"agreement": "addendum-a", "sources": ["add-lark"]}])
        result = self.recommend()
        self.assertEqual(result["suppliers"], ["lark"])

    def test_only_desk_visible_clauses_are_used(self):
        # The agreement source sits in an audience the desk cannot see.
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("add-mink", "mink", "20", audience="commercial"))
        self.open([{"agreement": "addendum-a", "sources": ["add-mink"]}], capacity=2)
        result = self.recommend()
        self.assertEqual(result["suppliers"], ["lark"])
        self.assertEqual(result["basis"]["scenarios"], 2)

    def test_agreement_stands_or_falls_as_a_whole(self):
        # One decision controls every source bundled in the agreement.
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("add-mink", "mink", "20"),
                     self.clause("add-otter", "otter", "15"))
        self.open([{"agreement": "addendum-a", "sources": ["add-mink", "add-otter"]}],
                  candidates=["lark", "mink", "otter"])
        self.ratify("ratified")
        result = self.recommend()
        self.assertEqual(result["suppliers"], ["otter"])
        self.assertEqual(result["basis"]["scenarios"], 1)

    def test_slots_insufficient_stops_issuing(self):
        self.seed_two_outcomes(capacity=1)
        error = self.assertStatus(409, "recommend-meeting",
                                  {"desk": "operator", "meeting": "m1",
                                   "recommendation": "r1", "at": self.stamp})
        self.assertEqual(error.code, "slots_insufficient")
        self.assertEqual(self.read()["open"], [])

    def test_uncoverable_scenario_stops_issuing(self):
        # If the agreement fails, no candidate has a measurable notice period.
        self.publish(self.clause("add-mink", "mink", "20"))
        self.open([{"agreement": "addendum-a", "sources": ["add-mink"]}])
        error = self.assertStatus(409, "recommend-meeting",
                                  {"desk": "operator", "meeting": "m1",
                                   "recommendation": "r1", "at": self.stamp})
        self.assertEqual(error.code, "scenario_uncoverable")

    def test_covered_plan_issues_nothing(self):
        self.seed_two_outcomes()
        self.recommend()
        self.sign()
        result = self.recommend("r2")
        self.assertEqual(result["state"], "covered")
        self.assertEqual(result["suppliers"], [])


class SigningAndRatification(MeetingCase):
    def test_signed_appointments_keep_slots_and_coverage_after_late_ratification(self):
        self.seed_two_outcomes()
        self.recommend()
        self.sign()
        self.ratify("rejected", at=self.stamp + 1)
        state = self.read()
        self.assertEqual(state["slots"], {"capacity": 3, "used": 2, "remaining": 1})
        self.assertEqual(state["signed"][0]["suppliers"], ["lark", "mink"])
        # The signed suppliers still cover the surviving scenario.
        self.assertEqual(self.recommend("r2")["state"], "covered")

    def test_late_ratification_stales_pending_recommendation(self):
        self.seed_two_outcomes()
        self.recommend()
        self.ratify("rejected", at=self.stamp + 1)
        error = self.assertStatus(410, "sign-meeting",
                                  {"desk": "operator", "meeting": "m1",
                                   "recommendation": "r1", "at": self.stamp + 2})
        self.assertEqual(error.code, "recommendation_stale")
        self.assertEqual(self.read()["signed"], [])

    def test_sign_then_ratify_order_persists_appointment(self):
        self.seed_two_outcomes()
        self.recommend()
        self.sign()
        self.ratify("ratified", at=self.stamp + 1)
        state = self.read()
        self.assertEqual(len(state["signed"]), 1)
        self.assertEqual(state["agreements"][0]["state"], "ratified")

    def test_signed_batches_accumulate_when_evidence_changes(self):
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("rec-sable", "sable", "45"))
        self.open([], candidates=["lark", "sable"])
        self.recommend()
        self.assertEqual(self.sign()["suppliers"], ["lark"])
        # Withdrawing lark's clause breaks the earlier coverage; a second batch is needed.
        self.call("withdraw-source", {"source": "rec-lark", "version": 1})
        self.assertEqual(self.recommend("r2")["suppliers"], ["sable"])
        self.sign("r2")
        state = self.read()
        self.assertEqual([batch["suppliers"] for batch in state["signed"]],
                         [["lark"], ["sable"]])
        self.assertEqual(state["slots"], {"capacity": 3, "used": 2, "remaining": 1})
        # The first batch's basis still shows the sign-off-time winner.
        self.assertEqual(state["signed"][0]["basis"]["winners"][0]["suppliers"], ["lark"])

    def test_source_change_stales_recommendation(self):
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("rec-sable", "sable", "45"))
        self.open([], candidates=["lark", "sable"])
        self.recommend()
        self.publish(self.clause("rec-lark", "lark", "35", version=2))
        self.assertStatus(410, "sign-meeting", {"desk": "operator", "meeting": "m1",
                                                "recommendation": "r1", "at": self.stamp})

    def test_irrelevant_source_does_not_stale_recommendation(self):
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("rec-sable", "sable", "45"))
        self.open([], candidates=["lark", "sable"])
        self.recommend()
        self.publish(self.clause("rec-zebra", "zebra", "10"))
        self.assertEqual(self.sign()["state"], "signed")

    def test_sign_is_idempotent(self):
        self.seed_two_outcomes()
        self.recommend()
        first = self.sign()
        second = self.sign()
        self.assertEqual(first, second)
        self.assertEqual(first["state"], "signed")

    def test_recommend_is_idempotent_for_unchanged_state(self):
        self.seed_two_outcomes()
        first = self.recommend()
        second = self.recommend()
        self.assertEqual(first, second)

    def test_recommend_conflict_after_state_change(self):
        self.seed_two_outcomes()
        self.recommend()
        self.ratify("rejected", at=self.stamp + 1)
        self.assertStatus(409, "recommend-meeting",
                          {"desk": "operator", "meeting": "m1",
                           "recommendation": "r1", "at": self.stamp + 2})

    def test_ratify_conflict_on_different_outcome(self):
        self.seed_two_outcomes()
        self.ratify("ratified")
        self.assertEqual(self.ratify("ratified")["state"], "ratified")
        self.assertStatus(409, "ratify-agreement",
                          {"desk": "operator", "meeting": "m1", "agreement": "addendum-a",
                           "outcome": "rejected", "at": self.stamp})

    def test_concurrent_ratify_and_sign_follow_commit_order(self):
        self.seed_two_outcomes()
        self.recommend()

        def run(action, data):
            for _ in range(20):
                try:
                    return ("ok", self.call(action, data))
                except ServiceError as exc:
                    if exc.status == 503:
                        continue
                    return (exc.status, exc.code)
            raise AssertionError("action kept returning 503")

        sign_data = {"desk": "operator", "meeting": "m1", "recommendation": "r1", "at": self.stamp}
        ratify_data = {"desk": "operator", "meeting": "m1", "agreement": "addendum-a",
                       "outcome": "rejected", "at": self.stamp}
        with ThreadPoolExecutor(max_workers=2) as pool:
            signer = pool.submit(run, "sign-meeting", sign_data)
            recorder = pool.submit(run, "ratify-agreement", ratify_data)
            signed = signer.result()
            recorded = recorder.result()
        self.assertEqual(recorded[0], "ok")
        state = self.read()
        self.assertEqual(state["agreements"][0]["state"], "rejected")
        if signed[0] == "ok":
            # Sign-off committed first: the appointment keeps its slots.
            self.assertEqual(state["slots"]["used"], 2)
        else:
            # Ratification committed first: the old recommendation is stale.
            self.assertEqual(signed, (410, "recommendation_stale"))
            self.assertEqual(state["signed"], [])


class ReadbackAndAccess(MeetingCase):
    def test_readback_shows_signoff_time_basis(self):
        self.seed_two_outcomes()
        self.recommend()
        self.sign()
        self.ratify("rejected", at=self.stamp + 1)
        batch = self.read()["signed"][0]
        # Two scenarios were feasible at sign-off, even though one is now decided.
        self.assertEqual(batch["basis"]["scenarios"], 2)
        self.assertEqual(batch["basis"]["agreements"], {"addendum-a": "pending"})
        self.assertEqual(batch["signed_at"], self.stamp)

    def test_revocation_hides_terms_but_keeps_coverage_basis(self):
        self.seed_two_outcomes()
        self.recommend()
        self.sign()
        self.call("block-desk", {"desk": "operator", "revision": 1, "at": self.stamp,
                                 "reason": "shift ended"})
        state = self.read()
        self.assertEqual(state["access"], "revoked")
        batch = state["signed"][0]
        self.assertEqual(batch["suppliers"], ["lark", "mink"])
        self.assertEqual(batch["basis"]["scenarios"], 2)
        for item in batch["basis"]["winners"]:
            self.assertIsNone(item["terms"])

    def test_revoked_desk_cannot_act(self):
        self.seed_two_outcomes()
        self.recommend()
        self.call("block-desk", {"desk": "operator", "revision": 1, "at": self.stamp,
                                 "reason": "shift ended"})
        self.assertStatus(403, "recommend-meeting",
                          {"desk": "operator", "meeting": "m1", "recommendation": "r2",
                           "at": self.stamp})
        self.assertStatus(403, "sign-meeting",
                          {"desk": "operator", "meeting": "m1", "recommendation": "r1",
                           "at": self.stamp})
        self.assertStatus(403, "ratify-agreement",
                          {"desk": "operator", "meeting": "m1", "agreement": "addendum-a",
                           "outcome": "ratified", "at": self.stamp})

    def test_read_requires_owning_desk(self):
        self.seed_two_outcomes()
        self.call("grant-desk", {"desk": "auditor", "revision": 1, "allow": ["field"], "deny": []})
        self.assertStatus(404, "read-meeting", {"desk": "auditor", "meeting": "m1",
                                                "at": self.stamp})


class Validation(MeetingCase):
    def test_open_requires_access(self):
        self.assertStatus(403, "open-meeting",
                          {"desk": "stranger", "meeting": "m2", "capacity": 2,
                           "as_of": "2026-10-20", "candidates": ["lark"], "at": self.stamp,
                           "agreements": []})

    def test_open_rejects_unknown_agreement_source(self):
        self.publish(self.clause("rec-lark", "lark", "30"))
        self.assertStatus(422, "open-meeting",
                          {"desk": "operator", "meeting": "m1", "capacity": 2,
                           "as_of": "2026-10-20", "candidates": ["lark"], "at": self.stamp,
                           "agreements": [{"agreement": "addendum-a", "sources": ["ghost"]}]})

    def test_open_rejects_shared_or_duplicate_agreement_parts(self):
        self.publish(self.clause("rec-lark", "lark", "30"),
                     self.clause("add-mink", "mink", "20"))
        shared = [{"agreement": "addendum-a", "sources": ["add-mink"]},
                  {"agreement": "addendum-b", "sources": ["add-mink"]}]
        self.assertStatus(422, "open-meeting",
                          {"desk": "operator", "meeting": "m1", "capacity": 2,
                           "as_of": "2026-10-20", "candidates": ["lark"], "at": self.stamp,
                           "agreements": shared})
        duplicated = [{"agreement": "addendum-a", "sources": ["add-mink"]},
                      {"agreement": "addendum-a", "sources": ["rec-lark"]}]
        self.assertStatus(422, "open-meeting",
                          {"desk": "operator", "meeting": "m1", "capacity": 2,
                           "as_of": "2026-10-20", "candidates": ["lark"], "at": self.stamp,
                           "agreements": duplicated})

    def test_open_rejects_bad_capacity_and_empty_candidates(self):
        self.assertStatus(422, "open-meeting",
                          {"desk": "operator", "meeting": "m1", "capacity": 0,
                           "as_of": "2026-10-20", "candidates": ["lark"], "at": self.stamp,
                           "agreements": []})
        self.assertStatus(422, "open-meeting",
                          {"desk": "operator", "meeting": "m1", "capacity": 2,
                           "as_of": "2026-10-20", "candidates": [], "at": self.stamp,
                           "agreements": []})

    def test_duplicate_meeting_rejected(self):
        self.seed_two_outcomes()
        self.assertStatus(409, "open-meeting",
                          {"desk": "operator", "meeting": "m1", "capacity": 2,
                           "as_of": "2026-10-20", "candidates": ["lark"], "at": self.stamp,
                           "agreements": []})

    def test_unknown_meeting_agreement_and_recommendation(self):
        self.seed_two_outcomes()
        self.assertStatus(404, "read-meeting", {"desk": "operator", "meeting": "ghost",
                                                "at": self.stamp})
        self.assertStatus(404, "ratify-agreement",
                          {"desk": "operator", "meeting": "m1", "agreement": "ghost",
                           "outcome": "ratified", "at": self.stamp})
        self.assertStatus(404, "sign-meeting",
                          {"desk": "operator", "meeting": "m1", "recommendation": "ghost",
                           "at": self.stamp})
