# Making the factory easier to trust

[Documentation index](README.md) · [Operating limits](../README.md#current-operating-limits)

Reviewed 12 December 2026 against main `a39a8f4`. The aim remains an installable
OpenHands companion that coordinates models and durable role handoffs. Reuse
OpenHands for agents, runtimes and scheduling; improve the current pipeline before
adding another orchestration platform. The recommendations below are a roadmap,
not a claim that all of these mechanisms are implemented.

## Practices worth adopting

| Practice | Current position | Smallest next step |
| --- | --- | --- |
| Explicit acceptance before execution | Issues carry requirements, but there was no task form | Use the new Factory task issue template: outcome, evidence, scope, prerequisites and rollback. It deliberately does not apply an execution label. |
| Review that converges | Rejection feedback and five bounded repairs persist; review text is still free-form | Track stable findings and disposition across rounds. Fix concrete acceptance failures; record optional improvements separately. After three unsuccessful repairs, diagnose repeated/new findings before using the two buffer rounds. Never auto-approve at the limit. |
| Reliable provider recovery | Ordered fallback, cooldowns and model provenance exist | Keep Claude → Astra 6.3 → Sol 6.2 in the operator configuration. Measure fallback success separately from review rejection and unsafe writer handoff. |
| Clear ownership between workers | Leases exist; an expired lease cannot prove an old writer stopped | Complete #26 with supported runtime lifecycle evidence. Keep unattended publication disabled until the real crash/late-writer pilot passes. |
| One reproducible configuration | Operator configs and a pinned runner exist; deployment changes still need manual coordination | Record code pin, config revision and effective models with each run. Validate changes before activating them in a drained runtime. |
| Acceptance evidence attached to changes | Checks and independent approval are tied to a commit | For UI changes, attach the exercised user flow and screenshot or recording. For provider changes, distinguish fixtures from real service evidence. |
| Measured improvement | Per-run evidence exists; no representative comparison benchmark is established | Replay a small set of previously difficult tasks from fixed commits. Compare completion within three repairs, exhausted budgets, regression rate, elapsed time and known cost. Missing usage is unknown, not zero. |
| Self-improvement under review | The factory has produced its own reviewed changes | Start with a periodic report over saved failures. Propose one bounded config/skill/code change per observed pattern; benchmark it before adoption. Avoid a new autonomous mutation loop. |

Three repairs is a target, not proof that a task is correct. Five is the upper
budget. A useful stop explains whether the missing ingredient is a failing test,
unclear requirement, provider capacity, insufficient independent reviewers, or an
unsafe runtime. A fresh authorized recovery must retain the old run and carry its
unresolved findings into a new isolated checkout.

## Delivery and issue completion

Keep implementation and external acceptance explicit in the issue. Close a
bounded repair when its criteria are met and its reviewed change is merged; leave
its parent deployment acceptance open when Docker, a disposable provider project,
or a clean installation is still unverified. Do not mark a historical failed run
successful merely because a later implementation supersedes it.

Sensitive changes to credentials, workflow permissions, publication policy,
review gates or persistent state need explicit risk and rollback evidence.
Checks must be run by the trusted workflow against the reviewed commit, rather
than inferred from an agent's claim. Policy changes should not silently weaken
the checks that authorize those same changes.

## Research and how it applies

- [LaunchDarkly: a small software factory](https://launchdarkly.com/blog/build-a-software-factory-small-enough-to-understand/)
  connects structured intake, plans, independent review, policy gates, delivery
  checks and artifacts. We can adopt the task form and evidence discipline while
  retaining this project's existing OpenHands components.
- [Warp: seven components](https://www.warp.dev/blog/7-ways-to-build-a-software-factory)
  emphasizes shared configuration, conversation history and task-specific
  benchmarks. Here that means one documented installation and measurements over
  the existing run store, not a replacement dashboard or scheduler.
- [Ben Holmes: a factory people use](https://www.warp.dev/blog/program-software-factory-as-code)
  separates clear tasks from product decisions and asks for UI verification and
  merge-risk evidence. Use these at intake and PR handoff, without adding a human
  approval step to every already-authorized routine repair.
- [Ben Holmes: self-improvement](https://www.warp.dev/blog/build-self-improving-software-factory)
  combines outcome/cost measurements with reviews of recurring failure patterns
  and proposed configuration changes. Begin with our small dataset and explicit
  evidence; do not trust a model score alone to authorize a merge.
- [OpenAI: harness engineering](https://openai.com/index/harness-engineering/)
  treats repository knowledge and an agent-visible test environment as core
  infrastructure. Keep reusable instructions concise and make missing capability
  visible instead of telling a stalled agent merely to try again.
- [Anthropic: long-running agents](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents)
  recommends incremental work with persistent progress and verification. Our
  recovery handoff should identify the last accepted result, unresolved findings
  and next check, rather than repeating the original task without context.

The two supplied X posts ([9 December](https://x.com/BHolmesDev/status/2130735556640362575)
and [24 November](https://x.com/BHolmesDev/status/2125351601431089418)) were verified
through X's public embed text and article titles. Their full articles were read
on the author's Warp site at the two Ben Holmes links above.
