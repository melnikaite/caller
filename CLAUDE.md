# caller

@AGENTS.md

## Claude Code specifics

- `.claude/agents/worker.md` — implementation subagent (model and effort pinned there).
- `.claude/settings.json` — shared permissions: test/lint/doctor commands are pre-approved; reading the
  real config `~/.caller/.env` is denied (it holds the owner's keys).

## Delegation


The main session is the orchestrator: it plans, reviews, and answers questions.
Delegate implementation to the `worker` agent using these rules:

- **Confirm scope before implementing anything.** If it's ambiguous whether the user wants analysis/a plan
  or actual code changes — or they explicitly asked to "look into," "analyze," "think about," or "plan"
  something — default to analysis-only: present findings/a plan and stop.
- **Do it yourself (no delegation) only if BOTH hold:** the edit touches 1–2 files in a precisely known
  location, AND the current session is not pricier to run than the worker (model tier *and* effort; the
  worker's are pinned in `.claude/agents/worker.md`). When uncertain, delegate. If the user deliberately
  switched the main session to a cheaper model than the worker's, don't hand bulk work to the worker
  without saying so.
- **Send a follow-up task to a live worker (SendMessage):** the next task touches the same code the worker
  just worked on, and no more than a couple of minutes have passed.
- **Spawn a new worker:** the topic/subsystem changed, the previous agent already completed a large task,
  or the tasks are independent — then spawn several in parallel, in one message.

After delegating, always review the resulting diff yourself.
