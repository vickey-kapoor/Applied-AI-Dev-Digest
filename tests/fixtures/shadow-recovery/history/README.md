# Verified shadow recovery history

Each manual run requires a committed JSON history file and its reviewed SHA-256.
Use namespace `digest-shadow-v1`, one Chicago `day` in YYYY-MM-DD form, a
`delivery` state, and the complete `delivered_identities` list. Allowed
history states are `pending`, `delivered`, `ambiguous_delivery`, `skipped`,
and `missed`. Use `pending` and an empty list only after verifying isolated
history for that scope. The recovery job also checks Redis for unresolved
delivery intents and pending audit events.

Recovery uses the committed preparation response fixtures with no live model.
Configure the `digest-shadow` GitHub environment with dedicated Redis
credentials before enabling `SHADOW_RECOVERY_ENABLED`.
