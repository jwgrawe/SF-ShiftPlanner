# The rules: where they live, and how to keep them manageable (R31)

*Why this exists:* rules have arrived one feedback round at a time, and each
was put where it was needed then. That worked, but it is how
«specific-rule-spaghetti» starts. This document takes stock of every rule
the planner follows today, says where each one is set and whether a manager
can see it, and proposes a structure that keeps new rules from piling up:
the data, the planner and the pages organised around the same few rule
*families*, with one sentence per rule written from live data.

The mock-up `docs/mockups/planregler-skisse.html` shows what the
Planregler page could look like (open it in a browser).

**Status (R31):** the proposal was approved and §4.1–4.3 and §5 are done
(D145–D149): the five staffing switches are one grid, swap pairs are
rotation roles, the ansvarsvakt settings are data, the catalogue
(`app/rulebook.py`) writes every rule on Planregler («Slik planlegges en
dag»), and the editor has «Hvorfor?» and a plan summary. Since R32 heavy-work intensity is edited in the app (Arbeidsbelastning, D151).
Still open (see `review-backlog.md`): the internal shift-group names,
one settings table, competency depth and demand-vs-capacity figures, and
retiring the step-by-step planner (§4.4). The inventory below describes the
state *before* R31.

---

## 1. Short answer

The planner's *core* is already in good shape since R29: one description
of the day (`problem.py`), one definition of a good plan (`evaluate.py`),
one solver (`optimiser.py`). New rules are now mostly «one more term in the
score» or «one more constraint», not a new step in a fragile order.

The spaghetti risk is in the **settings around the core**:

- The rules are set in **eight places in the app, three seed files with no
  page, and about ten constants in the code**. A manager can't see all of
  them, and some only exist in code.
- **How a function is staffed** is decided by **five switches** that interact.
- The **priorities** (what gives way when not everything fits) are numbers
  in code. The page shows the *choices* that change them (P1–P5), but not
  the ranking itself.
- The **old step-by-step planner** is a second implementation of the same
  rules, kept as a fallback. Every new rule has to be written twice, or the
  two drift apart.

The proposal (§4–§6) is about structure, not a rule engine: eight families
in the order the planner uses them, one catalogue that writes each rule as a
sentence from the current data, a few data clean-ups that merge the
overlapping switches, and pages that *draw* the rules (rotation diagram,
ansvarsvakt timeline, priority ladder, competency depth, «why is this person
here?» in the editor).

---

## 2. Inventory: every rule today

Kind: **hard** = the planner never breaks it (shown in red after a manual
edit) · **score** = weighed against the others · **choice** = a manager
picks how (Avvik og tiltak) · **notice** = only affects warnings.

| # | Family | Rule | Kind | Set where | Visible? |
|---|---|---|---|---|---|
| 1 | Who can be where | Competency per function | hard | Kompetanse | yes |
| 1 | | Job title excludes functions | hard | Stillinger | yes |
| 1 | | Exemptions (fritak, heavy work or one function) | hard | Grunndata | yes (admin only) |
| 1 | | Preferences («only utposter») | hard | Grunndata | yes (admin only) |
| 1 | | DK/DKK code → Driftskoordinator, all shift | hard | `functions.csv` (`lead_codes`) | **no** |
| 2 | When people are there | Shift times per code; leave/absence codes | – | Vaktkoder | yes |
| 2 | | Shifts without fixed times | – | Vakter uten fast tid | yes |
| 2 | | Partial absence trims the shift | – | code (`absences.py`) | no (behaviour) |
| 3 | How many are needed | Number per function and hour; zone totals as minimums | score | Grunnbemanning | yes |
| 3 | | Two crews at the handover hour are not «too many» | score | code (`problem.py`) | **no** |
| 3 | | Utposter by weekday | – | `weekday_rules.csv` (inactive) | no |
| 4 | How a function is staffed | demand / rest / ad hoc in the zone | – | `functions.csv` (`staffing_mode`) | partly |
| 4 | | Named or «etter behov» per shift group | – | Grunnbemanning | yes |
| 4 | | Night and weekend: only the ansvarsvakt is planned | – | `shift_group_modes.csv` + choice P6 | partly |
| 4 | | Whether a zone total exists | – | Grunnbemanning | yes |
| 5 | Rotation | Rotation time per shift group | – | Planregler | yes |
| 5 | | Uren ↔ Arbeidsbord swap | hard | Planregler | yes |
| 5 | | Arbeidsbord as the pool that fills gaps | hard | code (`problem.py`/`optimiser.py`) | **no** (text outdated) |
| 5 | | Never within uren, never ren ↔ steril; everyone else stays | hard | code | **no** |
| 5 | | Staying in uren a whole shift is costly | score | code (`WEIGHTS`) + choice P1 | partly |
| 6 | Ansvarsvakt | DK by day | hard | `lead_codes` | no |
| 6 | | Who may hold it (competencies) | hard | code (`ansvar.COMPETENCIES`) | **no** |
| 6 | | Never Mellomvakt | hard | code (`ansvar.NEVER`) | **no** |
| 6 | | Only in ren sone, on Sterrad (else Arbeidsbord), same post all shift, no rotation | hard + score | `functions.csv` (`ansvar`) + code | **no** |
| 6 | | The chain, ad hoc at night, prefer recent holders (28 days) | – | code | **no** |
| 7 | Heavy work | Intensity per function and time | score | `function_intensity.csv` only | read-only |
| 7 | | Weekly cap, target, threshold, window | score/hard | Planregler + choices P2/P3 | yes |
| 8 | When not everything fits | 13 weights (short 100, excess 40, stay 60 …) | score | code (`evaluate.WEIGHTS`) | **no** |
| 8 | | P1–P8, S1–S7, N1–N3 | choice/notice | Planregler → Avvik og tiltak | yes |
| – | Presentation | Worktables handed out fairly; tinted rows; names in the plan | – | Grunnbemanning, `functions.csv` | partly |

About ten of the rules a manager would expect to see are invisible today,
and the Planregler page describes rotation as it worked *before* R29.

---

## 3. What makes it spaghetti-prone

1. **Scattered settings.** The rules are set in Innstillinger, Stillinger,
   Kompetanse, Vaktkoder, Grunnbemanning, Planregler, Grunndata and Avvik og
   tiltak, plus three seed files with no page, plus code. Nothing shows the
   whole picture.
2. **Overlapping switches.** «How is Gangen staffed on aftenvakt?» depends
   on `staffing_mode`, `function_modes`, `shift_group_modes`, the zone total
   and P6. Change one and another may silently take over.
3. **Rules as side effects of data shapes.** The rotation rule is «side A ↔
   side B» plus a hard-coded meaning of side B as the pool. «Never ren ↔
   steril» exists only because nothing allows it.
4. **Hidden priorities.** The weights decide every trade-off, but only
   their indirect effects are visible.
5. **Two planners.** The step-by-step planner (several hundred lines, `fill_priority`,
   its own ordering) still has to follow every rule. It already doesn't
   know the new ansvarsvakt rule.
6. **Descriptions drift.** The same rule is described in a template, a CSV
   note, `decisions.md` and `how-the-planner-works.md`. They go stale one at
   a time, as the rotation text did.
7. **Internal names.** Code still says `tidligvakt/senvakt/helgevakt`, and
   the ansvarsvakt function id is `ren_dk_ansvarsvakt` for what is the
   Driftskoordinator. Every new rule needs a mental translation.

---

## 4. Proposal: eight families, one catalogue

### 4.1 Eight families, in the planner's order

Every rule belongs to exactly one family, and the families come in the
order the planner thinks:

1. **Hvem kan stå hvor** – competency, title, exemptions, preferences, lead codes
2. **Når er de her** – shift times, absences, leave
3. **Hvor mange trengs** – Grunnbemanning per hour, zone minimums
4. **Hvordan bemannes hver funksjon** – named / rest / etter behov / the zone distributes itself
5. **Rullering** – times, who swaps, the pool, who stays
6. **Ansvarsvakt** – who, where, when
7. **Tungt arbeid** – intensity, weekly limits, balance
8. **Når ikke alt går opp** – the priority ladder and the choices (Avvik og tiltak)

The same numbering is used everywhere: on the Planregler overview, in the
editor's «why» panel, in warnings («Sterrad mangler 1 kl. 18 – ③»), in
docs and in tests. A new rule from you is placed in a family first. If it
fits none, that is a design question to discuss, not something to bolt on.

### 4.2 One catalogue that writes the sentences (`app/rulebook.py`)

This would be a short list in code. `contingency.RULES` already works this
way for Avvik og tiltak. Each entry has:

- an id and a family, and its kind (hard / score / choice / notice);
- a function that **writes the rule as one Norwegian sentence from the
  current data**, e.g. «Ved rulleringspunktet (dagvakt 11, mellomvakt 16,
  aftenvakt 18) bytter uren sone og Arbeidsbord …»;
- where it is changed (a link) and the evaluator term that enforces it.

A **consistency test** checks that every evaluator term and hard check has a
catalogue entry, and the other way round. A rule can't be added to the
planner without a sentence on the page, and a sentence can't promise
something the planner doesn't do. The overview page, the printable
«regelbok» and the docs' rule list all come from this one source.

**Deliberately not a generic rule engine.** A rule language (if X then Y,
configured in the database) looks flexible, but every rule still has to
become constraints in the optimiser, and the language itself becomes the
spaghetti. At ~30 rules, typed code plus data tables plus the catalogue is
clearer and safer.

### 4.3 Data clean-ups (each a numbered migration, rehearsed on the anonymised DB)

| Today | Proposed | Gain |
|---|---|---|
| `staffing_mode` + `function_modes` + `shift_group_modes` + P6 | **One «bemanningsmåte» per function × shift group**: *navngis* / *resten* / *etter behov* / *sonen fordeler selv* / *ikke i bruk* | Five switches become one grid (mock-up §4). No hidden takeovers. |
| `rotation_swaps` with `zone:` tokens + hard-coded pool | **A rotation role per function**: *roterer* (uren), *reserve* (Arbeidsbord: swaps and fills gaps), *blir* (everyone else) | The rule the optimiser follows, stated directly. The diagram is drawn from it. |
| `functions.ansvar` + `ansvar.NEVER` + `ansvar.COMPETENCIES` | Ansvarsvakt settings as data: posts (preferred/fallback), shift groups that may hold it, competencies | Visible and changeable. No code constants. |
| `function_intensity.csv` (no page) | Editable on Planregler with the time ruler from «Vakter uten fast tid» | The last CSV-only rule gets a page. |
| `tidligvakt/senvakt/helgevakt`; `ren_dk_ansvarsvakt` | `dagvakt/aftenvakt/helg`; `ren_driftskoordinator` | Code and UI use the same words. |
| `planner_settings`, `contingency_settings`, `app_settings` | One settings table | One place, one log. |

### 4.4 Retire the step-by-step planner once HiGHS has proven itself

Once the app has run with HiGHS on the department PC for a few weeks,
delete `suggest_day_greedy` and `fill_priority`. If HiGHS ever fails, the
app should say so clearly («optimeringen virker ikke – kontakt …») instead
of quietly giving a worse plan that follows older rules. Then there is one
implementation of every rule.

### 4.5 How new rules come in

Each new rule goes through five questions, written into the catalogue entry
and `decisions.md`:

1. Which family?
2. Hard («never») or weighed («rather not»)? If weighed, against what?
   («Is one hour short worse than this?»)
3. Data or code? Can a manager change it, and on which page?
4. How is it shown: which sentence, which figure, which warning?
5. Which small example day shows it? That becomes a scenario test, and the
   anonymised days show whether the plans get better or worse.

---

## 5. Showing the rules where they matter

| Page | What to show | Why |
|---|---|---|
| **Planregler** → «Slik planlegges en dag» | The eight families as cards, each with its sentence (from the catalogue), a small figure and a link to where it is changed. Figures: **rotation diagram** (zones, ⟷ swap, Arbeidsbord as reserve, 🔒 stays, ✕ ren↔steril); **rotation timeline** (the three rotation points); **ansvarsvakt timeline** (DK → evening holder on Sterrad → night chain); **priority ladder** (bars from the weights, with plain comparisons such as «1 hour short = 2½ hours too many», and the P-choices next to the rows they change). | One page that answers «what does the planner do, and in what order?». Printable as the department's regelbok. |
| **Grunnbemanning** | The bemanningsmåte grid (function × shift group). Under the numbers, a strip of **demand vs. people normally on duty** per hour. | Shows where a shortfall is built into the numbers rather than the planner's fault. |
| **Kompetanse** | **Competency depth**: per function and shift group, how many on duty can do it (range over recent weeks) vs. how many are needed. | Shows where training would help most. On the real days, aftenvakt has as few as 4 for Kontrollsone and 5 for Sterrad. |
| **Dagsplan (editor)** | **«Hvorfor?»**: click a person to see the rules that decided their place, with family numbers. A **plan summary** («0 brudd · 1 time for lite på Sterrad 18–19 – ① for få kan Sterrad på aftenvakt»). | Explains each placement in the same words as the rules page. Builds trust and shows which rule to change. |
| **Person** | The rules that apply to this person: competencies, exemptions, preferences, heavy work this week vs. target/cap, ansvarsvakt eligibility. | One place to check one person. |
| **Avvik og tiltak** | Each choice shows the ladder rows it moves. | Makes the effect of a choice visible. |

All figures are drawn from the same data the planner uses. No hand-drawn
pictures to keep up to date.

---

## 6. Suggested order

1. **Catalogue + Planregler overview**: `rulebook.py`, the sentences, the
   consistency test, the four figures. No change to the planner.
   *(Largest visible gain.)*
2. **«Hvorfor?» in the editor and the plan summary**: the evaluator already
   knows each term; this attaches family numbers and sentences.
3. **Data clean-ups** (§4.3), one migration at a time, each with its figure
   updated: bemanningsmåte grid, rotation roles, ansvarsvakt settings,
   intensity page, names.
4. **Competency depth and demand-vs-capacity** strips.
5. **Retire the step-by-step planner** after a few weeks on HiGHS.

---

## 7. Open questions

1. Should managers be able to **change the weights** (e.g. a «how bad is
   one too many» slider), or only see the ladder and use the P-choices?
   *Recommendation: show, don't edit. The choices cover the real
   trade-offs, and free weights are easy to break.*
2. Is a **printable regelbok** (the overview as one A4/A3 page) useful,
   e.g. for new staff or for the union/HMS?
3. For the **«why» panel**: managers only, or also the board? *Recommendation:
   managers only. The board stays names, places and times.*
