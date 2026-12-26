"""The owner decides any change that could loosen the morning digest's spending."""

import unittest

import enforce
from plan import plan
from routine import costs

FILES = enforce.POLICY["cost"]
FLOW = ".github/workflows/process.yml"


def reasons(path, *lines):
    patch = "\n".join([f"diff --git a/{path} b/{path}", "@@ -1 +1 @@", *lines]) + "\n"
    return costs(patch, FILES)


class SpendingControls(unittest.TestCase):
    def test_every_edit_to_the_meter_needs_the_owner(self):
        self.assertIn("src/model_budget.py", FILES)
        self.assertTrue(plan(["src/model_budget.py"])["owner_review"])
        for line in (
            '+PRICES = {"any": (0, 0)}',
            "-        raise BudgetRefused()",
            "+    return 10**18",
        ):
            self.assertTrue(reasons("src/model_budget.py", line), line)

    def test_loosening_a_control_elsewhere_needs_the_owner(self):
        for path, *lines in (
            # A higher, missing or bypassed candidate limit.
            ("src/editorial_v2.py", "-ASSESSMENT_LIMIT = 25", "+ASSESSMENT_LIMIT = 250"),
            ("src/editorial_v2.py", "-        assessment_limit=ASSESSMENT_LIMIT,"),
            ("src/preparation_stage.py", "-            assessment_limit=assessment_limit,"),
            # A production call that no longer demands a budget.
            ("src/morning.py", "-        require_budget=True,"),
            ("src/morning.py", "-    require_budget=True,", "+    require_budget=False,"),
            ("src/morning.py", "-    require_budget=True,", "+    # require_budget=True,"),
            ("src/editorial_v2.py", "+    require_budget = False"),
            ("src/editorial_v2.py", "-    budget = ModelBudget(clock) if metered else None"),
            # Either amount, wherever it is set.
            ("main.py", '+os.environ["DIGEST_DAILY_MODEL_BUDGET_USD"] = "70"'),
            ("src/morning.py", '+os.environ["DIGEST_MONTHLY_MODEL_BUDGET_USD"] = "700"'),
            (FLOW, "+          DIGEST_DAILY_MODEL_BUDGET_USD: '70'"),
            (FLOW, "-          DIGEST_MONTHLY_MODEL_BUDGET_USD: ${{ vars.CAP }}"),
        ):
            self.assertTrue(reasons(path, *lines), (path, lines))

    def test_unrelated_work_stays_automatic(self):
        for path, line in (
            ("src/morning.py", '+    return {"status": "held"}'),
            ("src/morning.py", '+    if result.reason == "budget_refused":'),
            ("src/editorial_shortlist.py", '+    "comparison": r"baseline",'),
            ("tests/test_model_budget.py", "+    require_budget=True,"),
            ("docs/EDITORIAL_V2.md", "+DIGEST_DAILY_MODEL_BUDGET_USD=0.70"),
            (FLOW, "+    timeout-minutes: 15"),
        ):
            self.assertEqual(reasons(path, line), [], (path, line))


if __name__ == "__main__":
    unittest.main()
