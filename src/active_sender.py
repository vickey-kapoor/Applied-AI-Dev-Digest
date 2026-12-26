"""The one switch that says which sender may deliver.

The repository variable DIGEST_ACTIVE_SENDER selects a single sender. This
one acts only when it is unset or exactly `legacy`. Any other value, including
a typo, stops it: a missed digest is recoverable and a second sender is not.
"""

import os


class SenderNotActiveError(RuntimeError):
    """Another sender, or none, is selected."""


def require_legacy_sender() -> None:
    # GitHub passes an unset variable as an empty string.
    if os.getenv("DIGEST_ACTIVE_SENDER", "") not in ("", "legacy"):
        raise SenderNotActiveError("DIGEST_ACTIVE_SENDER does not select this sender")
