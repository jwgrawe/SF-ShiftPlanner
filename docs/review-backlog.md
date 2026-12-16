# Review backlog

Things that work today but were decided on limited information, or that
should be looked at again once the app has run for a while. This is not a
bug list: each item is a choice that should get a proper review.

How to use it: when an item comes up for review, look at the evidence it
names, decide, record the decision in `decisions.md`, and remove the item
here (or move it to «Reviewed» at the bottom with the decision number).

| # | What | Why review it | Where it lives | Decided | Evidence to look at |
|---|---|---|---|---|---|
| 1 | **Worktable distribution:** every row (department) gets one before any row gets two, in the rows' order (their priority); whoever is on Arbeidsbord all shift changes row at the rotation; never more than the stations – the rest go to Fleksibel (R36). | Revised in R36 after the ORT observation (people kept their row across the rotation while other rows stood empty). Still ignores each department's actual workload and skills per table. | Grunnbemanning → Arbeidsbord; `planner.assign_worktables` | D133, D156 | How often managers move people between tables; whether the priority order holds up. |
| 2 | **The weights** in «Når ikke alt går opp» (an hour short 100, too many 40, staying in uren 60, …). | Set from first principles and tested on two weeks of anonymised data. Managers may weigh things differently. | `evaluate.WEIGHTS`; shown on Planregler (family 8) | D140–D143 | See `weight-tuning.md`: run the what-if report on several weeks, and ask managers the pairwise questions. |
| 3 | **Intensity levels:** only three (vanlig 0, moderat 0,5, tungt 1,0), by whole hours; nights never heavy; the windows 07–22 are an assumption. | The levels came from a first conversation (D50, Q27). Some functions may be heavier at certain hours, and night work may count. | Planregler → Arbeidsbelastning | D50, D151 | HMS input; how the weekly counts compare with how staff experience the week. |
| 4 | **Weekly heavy-work numbers:** cap 3, target 1, threshold 1,0, window 28 days. | Chosen before there were real plans to count. | Planregler → Arbeidsbelastning | D51–D53 | The efficacy report: how often the target and cap are exceeded, and for whom. |
| 5 | **Who gets the ansvarsvakt at night and at weekends:** the one at work longest, then the one who has had it least in the last 28 days. | A reasonable default, but not discussed in depth. | `ansvar.chain`; Planregler 6.4 | D131 | Whether managers change the night/weekend holder in the editor, and how often. |
| 6 | **The handover hour:** two crews in the same hour never count as «too many». | Correct for the regular 14–15 overlap; may hide real overstaffing on days with unusual shift times. | `problem.build` (handover); Planregler 3.3 | D140 | Days where the hour after handover is also overstaffed. |
| 7 | **Weekends:** everything «etter behov», and Grunnbemanning has numbers for weekdays only. If someone names functions in the Helg column, the planner has no weekend numbers to plan against. | The Helg column was added in R31 (replacing P6); the weekend numbers were never needed before. | Grunnbemanning | D21, D145 | Whether weekends should ever be planned in full; if so, add weekend numbers first. |
| 8 | **A full new plan keeps locked placements.** «Lag hele planen på nytt» ignores the earlier plan but never moves a locked (🔒) placement. | A lock is an explicit choice, so this seemed safest – but a manager may expect «everything». | Editor toolbar; `editor.repropose` | D152 | Ask the managers once they have used it. |
| 9 | **A code ending in «*»** is read as the code without the star (paid lunch), unless the list has the starred code itself. | Ambiguous by nature: «XY*» could be XY with paid lunch or its own code. | `hr_import.with_star` | D150 | Codes the HR system actually exports with a star. |
| 10 | **Retire the step-by-step planner** once HiGHS has run on the department PC for a few weeks. | Two implementations of the same rules drift apart (it doesn't know the ansvarsvakt post rule). | `planner.suggest_day_greedy` | D140, D144 | The startup line on the PC; the log has no «optimeringen virket ikke» entries. |
| 11 | **Internal names:** the code still says `tidligvakt`/`senvakt`/`helgevakt` and `ren_dk_ansvarsvakt` where the app says Dagvakt/Aftenvakt/Helg and Driftskoordinator. | Every new rule needs a mental translation; a rename is a migration on the real database. | Throughout | – | Do together with another migration, rehearsed on the anonymised copy. |
| 13 | **Fleksibel counts as reserve at the rotation.** People in Fleksibel may be taken by a function that needs more after the rotation, like Arbeidsbord's reserve. | The owner said «assume yes for now» (R36). | `problem.build` (side_b); Planregler 4.4 | D156 | Whether managers move Fleksibel people at the rotation by hand anyway. |
| 14 | **An extra added from the plan** is a new person (`origin = import`, `source_label = manuell`) named «Etternavn Fornavn» so the next turnus or ukeplan with that name is the same person. A vikar gets a copy of the standard competency as their own rows. | A misspelt name makes a second person at the next import; the copied competency doesn't follow later changes to the standard set. | Day editor → «Legg til en ekstra på vakt»; `editor.add_extra` | D156 | Duplicates in Kompetanse after imports; whether managers spell names as HR does. |
| 12 | **Figures not built yet:** competency depth per shift group (Kompetanse) and demand vs. people normally on duty (Grunnbemanning). | Proposed in R31; they would show where shortfalls come from the data rather than the planner. | – | `rules-overview.md` §5 | – |

## Reviewed

*(none yet)*
