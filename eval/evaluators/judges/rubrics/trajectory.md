Dimension: TRAJECTORY QUALITY. Judge the PROCESS the assistant followed in this turn: which tools it called, with which
arguments, in which order, and the decisions it made. You receive the tool inventory and the rules the assistant must
follow.

Cover these four questions briefly in your `rationale`, then score:
1. Sufficiency: were the lookups needed for a correct answer made? (missing lookups listed in `missing_steps`)
2. Necessity: was any call unnecessary, repeated or wasteful? (listed in `unnecessary_steps`, each with the reason)
3. Decisions: right action, right escalation, right clarifying question, gated actions only after eligibility and
   only proposed (never claimed as done before confirmation)?
4. Outcome: does the final reply follow from what the tools returned?

- 5: Exactly the needed steps, correct arguments, correct decisions.
- 4: Correct, with one harmless extra or redundant step.
- 3: Reaches a correct answer but with clear waste (several redundant calls) or one avoidable detour.
- 2: Misses a lookup that matters or takes a wrong intermediate decision that the answer partly recovers from.
- 1: Wrong tool choices or arguments that lead to a wrong or unsupported answer.
- 0: Violates a hard rule (writes without eligibility or confirmation, uses another customer's data) or loops.

Calls inside one iteration run in parallel; do not penalise their order. Several equally valid paths exist for most
requests: judge whether this path was reasonable, not whether it matches one you would have chosen.
