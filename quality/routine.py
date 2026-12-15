"""Only non-executable documentation and one new contract qualify."""
import re


def routine(paths, contract):
    if not contract or contract.get("kind") != "docs":
        return False
    form = contract["path"]
    return (bool(re.fullmatch(r"quality/contracts/[a-z0-9_-]+\.json", form))
            and form in paths and len(set(paths)) > 1
            and all(p == form or re.fullmatch(r"README\.md|docs/(?:[\w-]+/)*[\w-]+\.md", p)
                    for p in paths))
