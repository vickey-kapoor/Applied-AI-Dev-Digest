"""Notes beside paid code say nothing about spending, so they need no owner."""

import sys

import pytest

from routine import flagged, spending
from test_within_budget import FLOW, SEAM, TREE, trees  # noqa: F401

URL = "KV_REST_API_URL: ${{ secrets.KV_REST_API_URL }}"
CAP = "DIGEST_DAILY_MODEL_BUDGET_USD: ${{ vars.CAP }}"
START = "require_budget=False):\n"


@pytest.mark.parametrize(
    "after",
    [
        {SEAM: (START, f'{START}    """Meter every request."""\n')},
        {SEAM: ("from openai", '"""The way to the meter."""\n\nfrom openai')},
    ],
)
def test_a_docstring_beside_the_meter_is_free(trees, after):  # noqa: F811
    assert flagged(*trees(after)) == []
    # Changing or removing it is free too.
    written = {SEAM: TREE[SEAM].replace(*after[SEAM])}
    assert flagged(*trees({SEAM: TREE[SEAM]}, written)) == []


@pytest.mark.parametrize(
    "after",
    [
        {FLOW: (URL, f"{URL}  # the spending record")},
        {FLOW: (CAP, f"{CAP}  # within the approved amount")},
        {FLOW: (CAP, f"# Set by the owner.\n          {CAP}")},
        {FLOW: (f"          {CAP}\n", f"\n          {CAP}\n\n")},
    ],
)
def test_a_comment_in_a_paid_workflow_is_free(trees, after):  # noqa: F811
    assert spending(*trees(after)) == []


@pytest.mark.parametrize(
    "after",
    [
        {SEAM: (START, f'{START}    """Note."""\n    client = OpenAI()\n')},
        {SEAM: (START, f"{START}    'Note' + str(client)\n")},
        {SEAM: ("if metered else client", "if False else client")},
        {SEAM: (START, f'{START}    """0"""\n    client = client or __doc__\n')},
        {SEAM: ("assess(assessor, item)", "assess(assessor, item, raw=True)")},
        {SEAM: (START, "require_budget=False, spare=None):\n")},
        {FLOW: (URL, "KV_REST_API_URL: ${{ secrets.OTHER_URL }}  # note")},
        {FLOW: (CAP, "DIGEST_DAILY_MODEL_BUDGET_USD: '${{ vars.CAP }}'  # quoted")},
        {FLOW: (CAP, "DIGEST_DAILY_MODEL_BUDGET_USD: ${{ vars.CAP }}# not a comment")},
        {FLOW: (CAP, f"{CAP}  # note\n          {CAP}")},
        {FLOW: (CAP, CAP.replace("USD: ", "USD: &cap ") + "  # note")},
        {FLOW: (f"          {URL}\n", f"        # {URL}\n")},
        {
            FLOW: TREE[FLOW]
            + "  deliver:\n    runs-on: ubuntu-latest\n    env:\n"
            + f"      {URL}\n    steps: []\n"
        },
    ],
)
def test_more_than_a_note_still_goes_to_the_owner(trees, after):  # noqa: F811
    assert spending(*trees(after))


def test_a_note_in_a_paid_script_is_part_of_the_script(trees):  # noqa: F811
    script = "run: |\n          python -m src.morning # MAX_ITEMS=4"
    before = {FLOW: TREE[FLOW].replace("run: python -m src.morning", script)}
    after = {FLOW: before[FLOW].replace("# MAX_ITEMS=4", "# MAX_ITEMS=9")}
    assert spending(*trees(after, before))


def test_without_a_parser_a_note_still_goes_to_the_owner(trees, monkeypatch):  # noqa: F811
    monkeypatch.setattr("cost_equivalence._SYSTEM_PYTHON", "/missing/python")
    monkeypatch.setitem(sys.modules, "yaml", None)
    assert spending(*trees({FLOW: (URL, f"{URL}  # the spending record")}))
