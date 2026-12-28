# Evaluation site

A view-only page showing how the digest is tested and what it did each day. It is a static page plus one function, `api/data.py`, with no build step, database, secrets or paid calls.

| Screen | Source |
| --- | --- |
| Daily review, offline evaluation | Receipts in `runs/` on the `quality-evidence` branch |
| Daily review, production | `data/digests.json` |
| Frozen cases | The datasets in `evals/` |
| Regression history | `quality/lessons.json` |

The function downloads both branches from the public repository. Vercel's CDN keeps the answer for an hour, so new records appear without a deployment. A failed download is never cached.

The Vercel project `digest-evaluation` is separate from the one that holds the live digest database. It has no Git connection, because every evidence receipt is a push and each push would start a deployment. After changing this folder, deploy it from here with `vercel deploy --prod`.
