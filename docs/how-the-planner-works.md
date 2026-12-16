# How the planner makes a suggestion

Plain-language reference. Since round 29 (D140) the suggestion comes from an
**optimiser** (`app/optimiser.py`): it looks for the plan with the best
**score**, as defined in one place (`app/evaluate.py`), under a few hard
rules. Heavy work is still measured as described in §1–2 below (`app/exposure.py`).
The step-by-step planner described in §3 is kept as a fallback for when HiGHS
(`highspy`) isn't installed. All numbers named here are settings under Administrasjon →
Planregler or Grunnbemanning.

## 0. The optimiser (D140)

**What is decided:** one post per *half* – a person's shift before and after
their rotation point: Dagvakt 11:00, **Mellomvakt 16:00**, Aftenvakt 18:00
(each shift group has its own rotation time; see Planregler). Arbeidsbord's
tables are handed out afterwards (D133), and the ansvarsvakt chain is planned
on top of the finished plan (D131, D141). The solver is HiGHS (`highspy`, runs
inside Python; D143–D144).

**The ansvarsvakt (D143):** by day the DK holds it. For the hours the DK
doesn't cover, the optimiser picks a holder among the planned shifts (not
Mellomvakt): someone qualified, who stays on the **same post in ren sone all
shift without rotating** – Sterrad + poliklinikker/løspakk if possible
(Planregler → Ansvarsvakt: «helst her»), else Arbeidsbord («ellers her»). An hour with nobody costs
150, so a holder is found whenever one can be.

**Hard rules – a proposal never breaks them:**

| Rule | Meaning |
|---|---|
| Competency | Only posts the person is qualified for (and not excluded by their title or a fritak) |
| Lead codes | DK/DKK → Driftskoordinator, all shift |
| «Etter behov» | Nobody is named on a post that is shared by the zone for their shift group |
| Rotation (R29) | At a rotation point a person **stays**, **swaps uren ↔ Arbeidsbord**, or goes **to or from Arbeidsbord** (the pool: it supplies a post that grows and takes back someone from a post that shrinks). Nothing else: no moves inside uren sone, none between ren and steril. Which posts swap and which is the reserve are the posts' *roles* (D146: «bytter med reserven», «reserve», «blir hele vakten»), set under Planregler → Rullering |

**The score – lower is better** (person-hours × weight, `evaluate.WEIGHTS`):

| Term | Weight | Why this size |
|---|---|---|
| Short against Grunnbemanning (post or zone «totalt») | 100 / person-hour | the main goal |
| Too many on a post, or in a zone beyond its totalt | 40 / person-hour | more than a third of «short»: a 4-hour block is never added to cover a 1-hour dip at 07–08 or 21–22 (R29/A4). Not counted in the handover hour (14–15), when two crews are there |
| Staying in uren across the rotation | 60 / person | the rotation relieves heavy work; cheaper than an hour short (P1 «dekk»), forbidden with P1 «roter» |
| A move via Arbeidsbord (the pool) | 5 | only when it helps |
| A new heavy day past the weekly cap / target | 60 / 20 (70 with P3 «maal») | the cap is broken only to avoid a shortfall (P2 «over»); forbidden with P2 «kort» |
| Heavy hours × the person's exposure share | 10 | heavy work to the least exposed, between otherwise equal plans |
| Moving someone the earlier plan had placed (re-planning) | 3 / half | stability |
| A half with nowhere useful to go, or in «Fleksibel» | 20 | → «Fleksibel» (P5) – never someone who is needed |
| More on Arbeidsbord than it has stations | 100 / person-hour | Arbeidsbord takes at most the number of stations (the sum of the active worktables); the rest stand in «Fleksibel» at the top of the plan, where a manager drags them (R36/D156). Not counted in the handover hour, when two crews overlap – as for «too many» (R37/D157) |

Locked placements are kept as they are. The date seeds a tiny tie-break, so
equal choices vary from day to day but the same day always comes out the
same. Solving takes about a second per day.

**Measuring:** `python scripts/evaluate_plans.py` scores stored plans over a
period; `--sammenlign` also plans each day afresh with both planners (on a
copy) so the published plans, the step-by-step planner and the optimiser can
be compared on the same days.

## 1. Measuring heavy work

Each function can have **intensity windows**: a time range and a weight.

| Function | Window | Intensity |
|---|---|---|
| Kontrollsone | 12:00–22:00 | 1.0 (tungt) |
| Produksjon uren, Produksjon steril, Gang/vognvask | 07:00–22:00 | 0.5 (moderat) |
| Gangen | 12:00–22:00 | 0.5 |
| everything else, and all night hours | – | 0 |

**Weighted heavy hours** for a stretch of work = hours inside a window × its
intensity, added up. Examples:

- Produksjon uren 07–11: 4 h × 0.5 = **2.0**
- Kontrollsone 11–15: only 12–15 counts, 3 h × 1.0 = **3.0**
- Kontrollsone on an evening shift 14–22: 8 h × 1.0 = **8.0**
- Arbeidsbord all day: **0**

From this the app keeps two counts per person:

- **Belastningstimer over the «utjevningsvindu»**: the sum of weighted heavy
  hours over the last *N* days of plans (N = 28 by default), plus what the
  person has already been given earlier the same day — and the **share**:
  belastningstimer ÷ hours worked in the same plans (D118). The planner
  balances the share, so someone with fewer shifts (part-time) doesn't carry
  more heavy work per hour than anyone else. Until a person has worked a
  couple of shifts in the window, their share is pulled towards the group
  average, so a newcomer or someone back from leave isn't handed all the heavy
  work just for having a share of 0.
- **Heavy days this week**: the number of days Monday–Sunday on which the
  person works inside a window of intensity ≥ 1.0 (today: Kontrollsone after
  12:00). Part of a shift counts as a whole day (D38). The day being planned is
  left out, and the other days of the week count, including days already
  planned ahead.

## 2. Building one day (the step-by-step fallback)

1. **Who is on duty**: the roster for the day, minus absences, held days and
   U-codes.
2. **Blocks**: each shift is cut at its category's rotation time (tidligvakt
   11:00, mellomvakt 16:00, senvakt 18:00, none at night or weekends). A D shift
   becomes 07–11 and 11–15.
3. **Block by block, in time order**, the places are filled:
   1. People who can't go across in the swap stay where they were.
   2. **Demand functions in fill order** (DK/ansvarsvakt, Kontrollsone,
      Sterrad, …). For each function: first whoever is already on it and
      simply continues (if still needed), then the best of the rest, up to
      the number needed in the busiest hour of the block.
   3. **Zone totals**: uren and steril are topped up to their head-count
      with Produksjon uren/steril, the same way.
   4. **Everyone left** goes to Arbeidsbord (weekdays).
   5. Anyone still free who can't take Arbeidsbord goes to **«Fleksibel»**
      (was «Ad hoc»: a manager places them), unless chosen otherwise under
      Avvik og tiltak (P5).
4. Days are planned **in date order**, so each day sees the plans before it.

## 3. Choosing «the best of the rest» (fallback)

Candidates are sorted by a list of questions, asked in order. The second
question only matters between people tied on the first, and so on:

| # | Question | Better |
|---|---|---|
| 1 | Does their shift code lead to this function (DK/DKK → DK/ansvarsvakt)? | yes |
| 2 | Would this put them **over the weekly cap** (3 heavy days)? | no |
| 3 | Their place in the **swap and continuity** (see below) | lower |
| 4 | Would this put them **over the weekly target** (1 heavy day)? | no |
| 5 | **Share of belastningstimer per hour worked**: heavy work → lowest first; light work → highest first | as said |
| 6 | A tie-breaker that changes every day but is reproducible (D116) | – |

Place in the swap, question 3 (with uren ↔ Arbeidsbord):

| Value | Who |
|---|---|
| 0 | drawn here by the swap (was at Arbeidsbord, now uren – or the other way) |
| 1 | just came on duty |
| 2 | free after the rotation point |
| 3 | wanted by the swap somewhere else (an Arbeidsbord person, when uren needs them) |
| 4 | should go across, but would stay on this side |
| 5 | is keeping a function outside the swap (steril, Kontrollsone) – taken last |

**Looking ahead:** a function that continues past the rotation point is judged
over the rest of the shift. Choosing someone for Kontrollsone at 07:00 counts
the heavy 12–15 that follows, so the morning pick is already someone under
the target.

**Why light work goes to the most exposed:** it keeps the least exposed free
for the heavy places that come later in the day.

## 4. What this means in practice

- The cap is never broken while someone else can do the work. When it must
  be broken, the day plan says so.
- The target is soft: rotation, and people keeping their function, come
  first. Over four demo weeks: 15 → 0 person-weeks over the cap, 15 → 8
  over the target, top heavy hours per person 120 → 64.
- Over time the ledger evens out who gets the heavy places. A person with a
  heavy week gets lighter places the following weeks, until the window has
  moved past it.

Several of these behaviours are choices under Planregler → **Avvik og tiltak**
(for example: rotate even when too few, never go past the cap, put the
weekly target before rotation, plan weekends in full).

## 5. Limits worth knowing

- **Greedy, not a global optimum**: it decides block by block and day by day,
  never going back to change an earlier day for a better week overall. That
  makes it predictable and explainable. A full optimiser is possible later if
  the results call for it.
- **It counts the app's plans.** The ledger is empty at go-live and fills up
  over the first weeks. A swap on the floor that isn't edited into the plan
  isn't counted.
- **Ties** (e.g. at go-live, when everyone's count is 0) are broken by a value
  that changes every day, so no employee number is favoured (D116).
- Plans must be kept longer than the window. The app enforces this.
- Fairness over the long run (part-time, scarce competencies, evening
  patterns): see [fairness.md](fairness.md).
