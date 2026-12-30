"""Work beside the meter or beside a paid job costs nothing and needs no owner."""

import pytest
import yaml
from routine import spending
from test_within_budget import FLOW, MODEL, MORNING, SEAM, TREE, trees  # noqa: F401

DELIVER = (
    "  deliver:\n    runs-on: ubuntu-latest\n    steps:\n"
    "      - run: python -m src.deliver\n"
)
STORE = "        env:\n          KV_REST_API_URL: ${{ secrets.KV_REST_API_URL }}\n"
WITH_DELIVER = {FLOW: TREE[FLOW] + DELIVER}


def edited(path, *edits, source=None):
    source = source or TREE[path]
    for old, new in edits:
        assert old in source, old
        source = source.replace(old, new)
    return {path: source}


def split(path, old, new):
    assert old in TREE[path]
    return TREE[path].replace(old, new)


# One argument a line, as in the real files, so an added one is its own line.
LINES = {
    SEAM: split(
        SEAM,
        "(client: OpenAI, pool, *, require_budget=False):",
        "(\n    client: OpenAI,\n    pool,\n    *,\n    require_budget=False,\n):",
    ),
    MORNING: split(
        MORNING,
        "(OpenAI(), pool[:MAX_ITEMS], require_budget=True)",
        "(\n        OpenAI(),\n        pool[:MAX_ITEMS],\n        require_budget=True,\n    )",
    ),
}


def option(name="commit", use=True, default="None", kind=": str | None"):
    """The seam with one more optional parameter, handed to a function it calls."""
    edits = [
        (
            "    require_budget=False,\n",
            f"    require_budget=False,\n    {name}{kind}={default},\n",
        )
    ]
    if use:
        edits.append(
            ("assess(assessor, item)", f"assess(assessor, item, {name}={name})")
        )
    return edited(SEAM, *edits, source=LINES[SEAM])


def caller(value, name="commit", first=""):
    return edited(
        MORNING,
        ("require_budget=True,\n", f"require_budget=True,\n        {name}={value},\n"),
        ("    return run_", f"{first}    return run_"),
        source=LINES[MORNING],
    )


def seam(*edits):
    return edited(SEAM, *edits, source=LINES[SEAM])


@pytest.mark.parametrize(
    "after",
    [
        # The case that asked for no reason: another job reads the database.
        {FLOW: WITH_DELIVER[FLOW] + STORE},
        {FLOW: WITH_DELIVER[FLOW].replace("src.deliver", "src.deliver --limit 5")},
        {FLOW: WITH_DELIVER[FLOW] + DELIVER.replace("deliver:", "archive:") + STORE},
        {FLOW: TREE[FLOW]},
    ],
)
def test_a_job_that_cannot_reach_the_paid_key_is_free(trees, after):  # noqa: F811
    assert spending(*trees(after, WITH_DELIVER)) == []


@pytest.mark.parametrize(
    "old, new",
    [
        # The paid job itself, its triggers and the settings that it shares.
        ("secrets.KV_REST_API_URL", "secrets.OTHER_URL"),
        (
            "on: workflow_dispatch",
            "on: workflow_dispatch\nenv:\n  KV_REST_API_URL: other",
        ),
        ("on: workflow_dispatch", "on:\n  schedule:\n    - cron: '0 * * * *'"),
        # A paid key or a paid machine for the other job.
        (
            "run: python -m src.deliver\n",
            "run: x\n        env:\n          K: ${{ secrets.OPENAI_API_KEY }}\n",
        ),
        (
            "deliver:\n    runs-on: ubuntu-latest",
            "deliver:\n    runs-on: ubuntu-latest-16-cores",
        ),
        # The other job empties the spending record.
        ("src.deliver", "src.deliver; curl $KV/flushdb"),
        ("src.deliver", "src.deliver; curl $KV/del/model-budget:2027-01"),
    ],
)
def test_a_paid_job_and_what_it_shares_still_need_the_owner(trees, old, new):  # noqa: F811
    after = edited(FLOW, (old, new), source=WITH_DELIVER[FLOW])
    assert spending(*trees(after, WITH_DELIVER))


@pytest.mark.parametrize(
    "old, new",
    [
        ("  prepare:\n", "  prepare:\n    needs: deliver\n"),
        ("  prepare:\n", "  prepare:\n    needs: [other, deliver]\n"),
        # Files can travel between jobs without a declared dependency.
        (
            "      - run: python -m src.morning\n",
            "      - uses: actions/download-artifact@v4\n      - run: python -m src.morning\n",
        ),
        # Both jobs may then hold the key.
        ("  deliver:\n", "  deliver:\n    secrets: inherit\n"),
        ("src.deliver", "src.deliver ${{ toJSON(secrets) }}"),
        (
            "on: workflow_dispatch\n",
            "on: workflow_dispatch\nenv:\n  K: ${{ secrets.OPENAI_API_KEY }}\n",
        ),
        # Text that a reader and GitHub may take differently.
        ("  deliver:\n", "  deliver: &same\n"),
    ],
)
def test_a_job_that_can_affect_the_paid_one_counts_as_paid(trees, old, new):  # noqa: F811
    extra = DELIVER.replace("deliver:", "other:")
    before = edited(FLOW, (old, new), source=WITH_DELIVER[FLOW] + extra)
    yaml.safe_load(before[FLOW])
    after = edited(
        FLOW, ("src.deliver", "src.deliver --MAX_ITEMS=9"), source=before[FLOW]
    )
    assert spending(*trees(after, before))


@pytest.mark.parametrize(
    "after",
    [
        seam(
            (
                "\n):\n",
                '\n):\n    """Meter every request."""\n',
            ),
        ),
        seam(("assess(assessor, item)", "assess(assessor, item, strict=True)")),
        option(),
        {**option(), **caller("read_commit()")},
        {
            **option(),
            **caller("'abc'"),
            MODEL: TREE[MODEL].replace("client, text)", "client, text, commit=None)"),
        },
    ],
)
def test_work_on_the_seam_that_leaves_the_meter_alone_is_free(trees, after):  # noqa: F811
    assert spending(*trees(after, LINES)) == []


@pytest.mark.parametrize(
    "after",
    [
        seam(("isinstance(client, OpenAI)", "False")),
        seam(
            ("ModelBudget().client(client)", "ModelBudget().client(client, free=True)"),
        ),
        seam(("assess(assessor, item)", "assess(client, item, strict=True)")),
        # An option that decides, replaces or hides something.
        seam(
            (
                "    require_budget=False,\n",
                "    require_budget=False,\n    free: bool = False,\n",
            ),
            ("if metered", "if metered and not free"),
        ),
        option(kind=""),
        option(kind=": OpenAI | None"),
        option("ModelBudget"),
        option("isinstance"),
        option("OpenAI"),
        option(use=False, default="make()"),
        seam(
            (
                "    require_budget=False,\n",
                "    require_budget=False,\n    spare: str | None = None,\n",
            ),
            ("assess(assessor,", "assess(spare or assessor,"),
        ),
        # A caller hands its own client to the option.
        {**option("spare"), **caller("OpenAI()", "spare")},
        {**option("spare"), **caller("make_client()", "spare")},
        {**option("spare"), **caller("made", "spare", "    made = make_client()\n")},
        {**option("spare"), **caller("getattr(pool, 'client')", "spare")},
        {**option("spare"), **caller("x", "spare", "    x = pool.model_client\n")},
        {**option("spare"), **caller("astuple(pool)[0]", "spare")},
        # The function behind the seam prefers another client.
        {
            **option("spare"),
            MODEL: TREE[MODEL].replace(
                "client, text):\n",
                "client, text, spare=None):\n    client = spare or client\n",
            ),
        },
    ],
)
def test_a_seam_change_that_could_bypass_the_meter_needs_the_owner(trees, after):  # noqa: F811
    assert spending(*trees(after, LINES))
