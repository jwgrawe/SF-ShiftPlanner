# Architecture review (R29, December 2026)

*Why this exists:* the app has grown round by round, each round adding rules
where they were needed. It works, but the latest feedback round (R29) showed
the cost: the same rule lives in several places, some rules exist only as
side effects of others, and the planner is a greedy filler whose behaviour is
hard to predict and hard to measure. This document takes stock and proposes
a structure that is easier to trust, test and extend. It is a proposal – the
open decisions are listed at the end.

---

## 1. What R29 revealed (root causes, reproduced on demo data)

| R29 point | What happens | Root cause |
|---|---|---|
| 7 – 4 people in Kontrollsone/Gangen at 07–08, 21–22 | Planned per *exact* shift interval: 18–21 (A1) is filled first, then 18–22 (A) sees an «empty» 21–22 and adds a full second crew for 18–22. | The planner fills «segments» (one per distinct start/end), each one demanding the *worst* hour inside it. Edge hours of short shifts make it stack people. |
| 8.1 – nobody rotates in aftenvakt | At 18:00 the demand functions are filled before the uren↔Arbeidsbord swap, and they take the Arbeidsbord people who should go to uren. Uren then refills itself with its own people. | The rotation rule is not a rule – it is a preference (a rank in a sort key), applied in an order that lets other steps win. |
| 8.2 – Arbeidsbord nearly empty in aftenvakt | Arbeidsbord gets whoever is left after everything else; the stacking in point 7 leaves nobody. | Same as 7. |
| 6 – one person on Gangen all aftenvakt | Gangen is on the uren side of the swap; with nobody on Arbeidsbord to swap with (8.2), they stay. | Same as 8. |
| 10 – moves between ren and steril | Steril goes 1→2 at 11:00; the planner takes the second person from wherever is cheapest (Arbeidsbord, Sterrad). | The «only uren ↔ Arbeidsbord» rule exists only as swap data; nothing *forbids* other moves. |
| 5 – Sterrad + poliklinikker rotates | Its number drops 2→1 at 11:00, so one person becomes «free» and is placed elsewhere. | Same as 10. |
| 2.2 – a 14–15 absence removed the whole 11–15 block | `absences.register` deletes every placement that *overlaps* the absence. | Availability is not a concept of its own; each feature edits placements directly. The planner also ignores partial absences, so a new proposal would put the person back. |
| 2.1 – «er meldt fraværende, men står fortsatt i planen» | Fires for any absence where the person has any placement, even outside the absent hours. | Same as 2.2. |
| 3 – ansvarsvakt only in ren sone | Not possible today: the ansvarsvakt chain is planned from shifts only, without knowing where people are placed. | The chain and the plan are separate computations. |
| 9 – a «Mellomvakt» column | 12–20 shifts are a category of their own with their own rotation (16:00). | An internal category that isn't an official designation. |

Demo data hid points 7–10 because every demo aftenvakt is 14–22. With the
realistic mix (A 14–22, A1 13:30–21, A2 15–22, A4 14:30–22, D/D1/D2) every
one of them reproduces. **This is the strongest argument for testing on
(anonymised) real data** – see §6.

---

## 2. Data and naming: what is tangled today

**Words.** The same thing has several names, and some names mean two things:

| Concept | In the UI | In code/data today | Problem |
|---|---|---|---|
| Shift group | Dagvakt / Aftenvakt / Nattevakt / Helg | `tidligvakt` / `senvakt` / `mellomvakt` / `nattevakt` / `helgevakt` | Code and UI disagree; `mellomvakt` isn't real. |
| A person's duty that day | vakt | `roster` row + `start_override` + `end_override` + `category_override` + `hold` + `absences` + `roster_overrides` + `roster_pending` + `manual_shift_times` | Nine places decide «when is this person here?». |
| Shift type | vaktkode | `shift_codes`, `shift_code_defs`, `learned_shift_codes` | Three tables. |
| Where someone works | funksjon / arbeidsbord | `functions`, `worktables`, `worktable_types` | Fine, but «Arbeidsbord» is both a function and a set of stations. |
| How a function is staffed | – | `functions.staffing_mode` (demand/remainder/adhoc/adhoc_zone) + `function_modes` (etter_behov/navngitt) + `shift_group_modes` (planlegg/kun_ansvarsvakt) + whether a zone total exists | Four switches; their combination decides behaviour implicitly (adding a ren «totalt» would silently turn Arbeidsbord from «everyone left» into «fill to N»). |
| Numbers per hour | grunnbemanning | `staffing_demand` with `row_type`, `category` (normal / rullering_fra_sf / fast – *not* the shift category), `function_ids` as a `;`-list, group demand «booked on the first member» | Overloaded column names; a group is a string convention. |
| The ansvarsvakt | ansvarsvakt (a marking) | function `ren_dk_ansvarsvakt` (which is the *Driftskoordinator*) + `ansvar_assignments` | The id says the opposite of what it is. |
| Settings | – | `planner_settings`, `contingency_settings`, `app_settings` | Three key-value tables. |

**Logic in several places.** Coverage per function and hour is computed in
the planner, in `checks.py`, in the editor's badges and (implicitly) in the
grid. Each computes it slightly differently (whole hours, segments, groups),
so they can disagree – the badge and the warning list can say different
things about the same plan.

**Schema changes** are ad hoc `_ensure_column` calls (17 of them) with no
version number. Renaming or merging things (Sterrad + Poliklinikker now) has
no safe, repeatable path.

---

## 3. Proposed structure

```
HR exports ─┐                                   ┌─> Grid / editor (managers)
Absences ───┤                                   ├─> Board / printout (public)
Rules ──────┼─> 1. DayProblem ─> 2. Planner ─> Plan ─> 3. Evaluator ─> findings, badges, metrics
Grunnbem. ──┘    (pure data)     (pure function)            (pure function)
```

1. **DayProblem** – one function builds, from the database, everything the
   day is about, as plain Python objects (no SQL beyond this point):
   - *people* with competencies and restrictions,
   - *availability*: each person's intervals on duty – the shift **minus**
     absences, partial ones included. **One** place answers «when is this
     person here?» (today: nine);
   - *blocks*: each shift group cut at its rotation time (Dagvakt før/etter
     11, Aftenvakt før/etter 18). People belong to a block by their shift,
     whatever their exact start/end;
   - *demand*: per post and hour (zone totals as minimums);
   - *rules*: an explicit **transition table** – which moves are allowed at a
     rotation point (uren ↔ Arbeidsbord; everything else: stay), plus
     competency, lead codes, «etter behov», heavy-work limits.

2. **Planner** – `plan(problem) -> Plan`, a pure function: same problem in,
   same plan out (the date seeds the tie-breaks). It searches for the plan
   with the best **score** (see 3) under the hard rules. Small enough to
   search properly: ~40 people × ~10 posts × 4 blocks.

3. **Evaluator** – `evaluate(problem, plan) -> Score` lists every rule
   violation and every metric, each with a weight:
   - *hard* (never in a proposal; flagged in red after manual edits):
     placed without competency, outside availability, a forbidden move at a
     rotation point, ansvarsvakt outside ren sone, two places at once;
   - *soft* (minimised): shortfall per post and hour (weighted by post
     priority), excess per post and hour, people who should have rotated but
     didn't, heavy-work balance, worktable spread, and – when re-planning –
     *changes from the plan people have already seen* (stability).

   The **same evaluator** produces the warnings list, the editor's −1/+1
   badges, the check after an absence, and the test assertions. One
   definition of «what is wrong», used everywhere.

4. **Views** only read a Plan and its evaluation.

**Why a score rather than more rules in the greedy filler?** Every R29 bug
is a rule that lost to another rule because of *order*. With a score there
is no order: a forbidden move is impossible, and a shortfall weighs more
than an excess, everywhere at once. It also makes quality *measurable*: the
score of a proposal, and how much managers had to change before publishing,
can be tracked over weeks («the efficacy of the algorithm»).

**Search method.** Two options; I recommend the first:
- *Construction + local search* (the approach of Timefold/OptaPlanner):
  build a feasible plan, then repeatedly try moves (change a person's post,
  swap two people) that improve the score. No new dependencies; fast at our
  size; easy to explain. Not provably optimal, but measurable.
- *Integer programming* (PuLP/HiGHS): provably optimal, but adds a solver
  dependency on the hospital PC and makes some rules (fair rotation of
  tables, «the one who stays longest») awkward to express. Useful as an
  offline check in tests that the local search finds the optimum on small
  cases.

**Schema.** Introduce versioned migrations (`PRAGMA user_version`, one
numbered step per change). The planned steps: shift-group ids
`dagvakt/aftenvakt/nattevakt/helg` (drop `mellomvakt`); the Driftskoordinator
function id; merge Sterrad + Poliklinikker (function, competency, history);
demand groups as rows of their own instead of `;`-strings; one
`availability_changes` table (absence/partial absence/time correction)
replacing the scattered overrides. Each step tested on a copy of real data.

---

## 4. How we keep it reliable

- **Invariant tests** over many generated days (random rosters with the
  real mix of shift times, absences, competencies): a proposal never breaks
  a hard rule; the score is never worse than the old planner's; re-planning
  an unchanged day changes nothing; an absence only trims.
- **Golden days**: a handful of anonymised real days with the plan managers
  accepted, kept as fixtures. A change to the planner shows exactly which
  placements move and how the score changes.
- **One evaluator** as described: if the editor, the warnings and the
  tests use the same code, they cannot disagree.
- **Efficacy report** (`scripts/evaluate_plans.py`): over a date range,
  shortfall/excess hours per post, rotation compliance, heavy-work balance,
  and the number of manual changes between proposal and published plan.

---

## 5. Order of work (proposal)

1. **Now, small and safe:** partial absences trim instead of delete, and the
   warning only fires for real conflicts (R29 2.1/2.2); the anonymiser.
2. **DayProblem + Evaluator**, with no change to behaviour – the evaluator
   first *measures* today's planner (a baseline on anonymised real days).
3. **New planner** behind a switch; compare scores on the same days; switch
   over when it is better everywhere. This fixes R29 3, 5, 6, 7, 8, 10 at the
   root.
4. **Migrations**: shift-group ids and Mellomvakt (R29 9), Sterrad +
   Poliklinikker (R29 4), demand groups, availability table.
5. **Editor as the day view** with the absence section (R29 1); the list
   editor removed.

Steps 2–3 are the bulk; 1, 4 and 5 can be interleaved as decisions land.

---

## 6. Would the real database help?

Yes, materially:
- the **real mix of shift times and competencies** is what triggers the
  bugs demo data hides (§1);
- **golden days** and the **efficacy baseline** need real days;
- the migrations (merging Sterrad + Poliklinikker, renaming shift groups)
  should be rehearsed on a copy of the real data before they run on it.

`scripts/anonymise_db.py` makes a copy to share: invented names («Ansatt 07»)
and ids, job titles replaced (their rule kept), absence types/notes and
leave codes removed, every free-text field, log, raw import and account
removed, then every remaining text checked against every real name, name
part, PersonID, title and account – if anything matches, no copy is written.
The key from invented to real names stays on the PC (`data/private/`). Note:
pseudonymised is not anonymous – someone who knows the roster could
recognise a person by their pattern of shifts – so the copy should be shared
only for this work and deleted afterwards.
