# Fine-tuning the weights – a proposal (R32)

The planner chooses the plan where the weighted sum of everything that goes
wrong is smallest (`evaluate.WEIGHTS`, shown as the ladder on Planregler →
«Når ikke alt går opp»). The numbers will need adjusting once the app has
been used for real. This note proposes how to do that safely. Nothing here
is built yet; it is a design for discussion.

## What makes weight-tuning risky

- **The numbers interact.** «Too many» is 40 so that four extra hours (160)
  always cost more than one hour short (100): the planner never stacks a
  whole block of people to cover a single-hour dip. Raise it to 30 and that
  guarantee is gone, though nothing on the screen says so.
- **Small changes can have large effects, or none.** The planner jumps
  between quite different plans when two terms cross. Moving a weight from
  60 to 55 may change nothing; moving it to 45 may change every day.
- **The effect is invisible until plans are made.** A slider gives no
  feedback about what will actually happen.
- **It is hard to undo by memory.** «What was it before?» has to be
  answerable.

## Proposed design

**1. Relative, not raw.** Show every weight as a multiple of the yardstick
(one hour with one person too few = × 1), as the ladder already does. The
control is a slider on a logarithmic scale from × 0,1 to × 3, with the
current value and the standard value both marked. Raw numbers stay
internal.

**2. Built-in relationships are visible, and warned about.** The few
relationships that matter are stated next to the controls. For example:
«For mange må veie under 1/3 av for få – ellers kan planleggeren sette inn
fire timer ekstra for å dekke én time.» When a slider crosses one, the page
says so before saving, in plain language. The hard rules (competency,
rotation, …) are not weights and cannot be weakened here.

**3. «Prøv» before «Ta i bruk».** A change is first a *draft*. «Prøv»
re-plans a set of reference days with the draft weights and with the current
ones, and shows the difference in the terms managers care about:

| | Nå | Med endringen |
|---|---|---|
| Timer med for få | 12 | 9 |
| Timer med for mange | 6 | 14 |
| Ble stående i uren sone | 4 | 1 |
| Tunge økter over målet | 3 | 3 |
| Plasseringer som endres | – | 37 |

The reference days are the last few weeks plus a handful of saved «golden
days». `scripts/evaluate_plans.py --sammenlign` already does the core of
this. Only after looking at the comparison does «Ta i bruk» save.

**4. Ask instead of slide (optional, friendlier).** For managers who don't
want to think in numbers: a short set of either-or questions – «Hva er
verst: at én blir stående i uren sone hele vakten, eller en time med én for
lite på Sterrad?» – with a «like ille» option. The answers set the weights
(pairwise comparison, as in AHP), and the resulting ladder is shown for
confirmation. This also documents *why* the weights are what they are.

**5. Versions, not edits.** Every saved set of weights is a named version
with who, when and a required «hvorfor» note, in the Planregler log.
«Tilbake til standard» and «tilbake til forrige» are one click. A plan
remembers which version made it, so the efficacy report can compare
periods.

**6. Few people, clear effect.** Only administrators can change weights.
New weights apply to new proposals only: plans already made are not
touched, as with every other rule. The ladder on Planregler shows the
weights in use, and the standard value where they differ.

## Suggested order

1. Extend the efficacy report so it can compare two weight sets on the same
   days (script only, no UI). Use it to review the current weights
   (review-backlog item 2).
2. Store weights as data with versions (a migration; `WEIGHTS` becomes the
   standard).
3. The «Vekting» page with relative sliders, relationship warnings and
   «Prøv» → «Ta i bruk».
4. Optionally, the pairwise questions.
