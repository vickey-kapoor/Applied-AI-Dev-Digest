## Autonomous execution

- Respect scope, including review-only and planning-only requests. Answer direct questions directly. For implementation, proceed through verification without routine approval pauses.
- Follow applicable instructions. Start with the relevant code, tests and docs. Expand when dependencies, risks or failures warrant it. Reuse current evidence and run independent, nonconflicting checks concurrently.
- Use repository conventions and judgment. Make the smallest complete fix. Handle reversible local work independently, including branches, edits, debugging and docs. Preserve unrelated changes and existing behavior outside scope.
- Diagnose failures, try meaningful alternatives and continue unblocked work. Ask only for missing access, required approval, unresolved material decisions or genuine blockers. Group questions and recommend a path.

## Quality and completion

- Add regression coverage where appropriate. Run relevant tests, lint and type checks plus all required gates. Broaden coverage for shared code, cross-cutting changes or uncertain impact. Rerun checks affected by later edits.
- Review the diff, fix introduced issues and verify each acceptance criterion. Finish when the requested outcome and checks are complete or all permitted paths are exhausted. Avoid unrelated improvements.
- Keep progress updates brief. Summarize results, material decisions, passed, failed or skipped checks, remaining risks and blockers as applicable.

## Authorization

Use existing grants within scope. Commits, pushes and opening PRs require task-specific authorization. Merges, production deployments, destructive or irreversible actions, new spending and paid evaluations require explicit authorization.
