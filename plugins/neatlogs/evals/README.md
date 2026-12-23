# Agent tests for the plugin

Each case gives a real request to Claude Code, once with this plugin and once without it, and grades both. They run on your own Claude account and use credits. NeatLogs is never contacted: its MCP answers come from `mocks/`.

```sh
claude plugin eval plugins/neatlogs --runs 1 --concurrency 2 --max-cost-usd 5 --no-publish
```

The agent gets no terminal, so `signed-out` checks which command it names, not that it runs it. Add `--case <name>` for one case. Before you change a skill, add a case for the behaviour you want and see it fail. If a case scores the same without the plugin, the skill adds nothing there: shorten it or remove it. `not-ours-*` cases check that our skills stay out of unrelated work.
