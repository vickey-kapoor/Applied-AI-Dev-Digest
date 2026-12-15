"""The same allowlist is applied by the reporter and the trusted controller."""
import re


def routine(paths, contract, touched=()):
    paths = set(paths)
    if contract is not None:
        form = contract["path"]
        if (contract["kind"] != "docs" or form not in paths
                or not re.fullmatch(r"quality/contracts/[a-z0-9_-]+\.json", form)):
            return False
        paths.remove(form)
    return bool(paths) and not touched and all(
        re.fullmatch(r"README\.md|docs/(?:[\w-]+/)*[\w-]+\.md|tests/test_[a-z0-9_]+\.py", p)
        and p != "tests/test_quality_memory.py" for p in paths)
