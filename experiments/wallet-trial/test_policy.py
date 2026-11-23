"""Business logic tests with a simulated verifier response, separate from real proof tests."""
import unittest
from trial import Trial, REVIEW_TEXT, policy

def verifier_result(request, action, target):
    registry, kind, statement = policy(action, target)
    return {"challenge": request["challenge"], "block": "local-simulation",
            "credentialStatements": [{"id": f"did:ccd:testnet:sci:{registry}:0/credentialEntry/" + "a"*64,
                                      "type": [kind], "statement": [statement]}]}

class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.trial = Trial()

    def complete(self, action, target):
        req = self.trial.start(action, target)
        res = verifier_result(req, action, target)
        self.trial.finish(req["challenge"], res)
        return req, res

    def move_in(self):
        self.complete("rent", "B02")
        self.trial.move()

    def test_precheck_alone_grants_no_resident_rights(self):
        self.complete("rent", "B02")
        for action, target in [("parking","B"), ("review","示范社区")]:
            with self.assertRaises(ValueError):
                self.trial.start(action,target)

    def test_wrong_lease_cannot_confirm_move(self):
        self.complete("rent", "A02")
        with self.assertRaises(ValueError):
            self.trial.move()

    def test_review_needs_no_parking_approval(self):
        self.move_in()
        self.complete("review","示范社区")
        self.assertEqual(self.trial.parking, set())
        self.assertEqual(self.trial.reviews,[dict(community="示范社区", badge="已验证在住", text=REVIEW_TEXT)])

    def test_parking_receipt_cannot_publish_review(self):
        self.move_in()
        _, parking_result = self.complete("parking", "B")
        review = self.trial.start("review", "示范社区")
        with self.assertRaisesRegex(ValueError,"挑战值"):
            self.trial.finish(review["challenge"], parking_result)
        self.assertEqual(self.trial.reviews, [])

    def test_wrong_rule_on_same_challenge(self):
        self.move_in()
        req = self.trial.start("review","示范社区")
        with self.assertRaisesRegex(ValueError,"条件"):
            self.trial.finish(req["challenge"],verifier_result(req,"parking","B"))
        self.assertEqual(self.trial.reviews, [])

    def test_same_verified_request_cannot_be_consumed_twice(self):
        self.move_in()
        req, res = self.complete("review","示范社区")
        with self.assertRaises(ValueError):
            self.trial.finish(req["challenge"],res)
        self.assertEqual(len(self.trial.reviews), 1)

if __name__ == "__main__":
    unittest.main(verbosity=2)
