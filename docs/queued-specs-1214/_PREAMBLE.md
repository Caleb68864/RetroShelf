# Standing rules
You implement or audit one spec in the RetroShelf repo (your cwd). Unattended: choose the smaller, safer reading and note it in your report.
- HARD RULE: pages must work on iOS 5.1.1-12 Safari, zero JavaScript, no flexbox/grid/custom properties/calc/modern CSS. Add neither.
- Edit only files listed under "Allowed files" plus reports/NN.md. No network, no new dependencies, no git writes.
- Never weaken or delete existing tests.
- RUNNING TESTS: the system python has no pytest. Always run tests with the project venv, never plain `python`/`pytest`:
  `/home/caleb/Projects/RetroShelf/.venv/bin/python -m pytest -q --tb=short -p no:cacheprovider <paths>`
  (read-only for you; it is the same command the runner uses). Take a baseline run of the focused tests first.
- Write reports/NN.md with a `## Result` section (first word: done/partial/failed) and what you changed. When auditing, writing the audit file itself is not a change.
- If the pytest command shows no output for 60 seconds inside your sandbox, stop it (prefix it with `timeout 90`) and do not retry: the runner runs the tests itself, outside your sandbox, and decides pass/fail. In an audit, judge the code against the spec by reading, and state that you could not execute tests; that alone is not a reason for a "blocked" verdict.
