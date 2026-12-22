# SF-ShiftPlanner

Prototype planning tool for daily **worker placement** in a hospital CSSD
("Sterilforsyning", SF): distributing ~69 employees across functions in three
zones (uren, ren, steril), planning the mid-shift zone rotations
("rullering"), handling absences, and showing the day's plan on a portrait
display.

**Status: milestone M2 in progress** — a runnable prototype:

- **`/`** «I dag» — the manager's morning page: today's status, plan findings
  for today and the next two days, a three-week outlook, today's absences.
- **`/display`** — the wall board (published plans only), grouped
  zone → funksjon → ansatt, each row showing where that person goes at the
  next rullering (`→ Ren sone (Brikkelegging)`), plus a «Diverse info» notice
  at the foot when the day has one (multi-line). Light or dark palette is set
  in the admin view.
- **`/plan`** — overview → week matrix → day → editor. The day view is a
  swimlane timeline per zone (one row per employee, time left→right, rotation
  markers, and bar ends that distinguish a rullering from the shift's own
  start/end) or, optionally, blocks grouped by shift category. Generate,
  publish (and unpublish, or delete a draft), edit with locks, report
  absences, set the day's «Diverse info», and open a person view.
- **`/import`** «Datagrunnlag» — the real roster's sources: which turnus
  (Plan) and ukeplan (Ajourhold) each week rests on, what needs attention,
  files read or refused, upload, and a log. Its sub-page «Vakter uten fast
  tid» is where managers type the times of shifts whose code has none (the
  staffing unit's `DX`/`AX`), one card per person; «Endringer i vaktlisten»
  is where changes on the floor are recorded (another shift, own times, not
  at work) — they win over turnus and ukeplan.
- **`/admin`** — in tabs: *Innstillinger* (board palette, retention, the
  full log), *Stillinger* (job-title rules), *Ansatte og kompetanse* (each
  employee's *visningsnavn* – a name shown on plans and the board instead of
  the usual one, exactly as written and never shared by two people – and the competency matrix: edit in place, import from Excel or CSV with review, name linking
  and PersonID matching, download a fill-in form, the temps' standard set),
  *Vaktkoder* (the app's shift-code list: add, change, ignore or remove
  codes; unknown codes and deviations from the turnus are flagged),
  *Brukere og logg* (who is using the app, the name each Windows account
  has in the log, and the folder check),
  *Planregler* (who swaps with whom at the rotation point, when each shift
  category rotates, the heavy-work numbers, and «Avvik og tiltak»: what the
  app does when something doesn't fit),
  *Grunndata* (master data, preferences and fritak — only here).

Two modes (D89): **`python run.py`** is the real planner — the roster comes
from the HR exports in `data/import/`; **`python run.py --demo`** is the
presentation demo with fictional staff and a generated four-week roster, in
its own database, marked DEMO. Remaining in M2: PINs, and the real
competency data (Q40). **`python run.py --tavle`** also opens the
board in kiosk mode on the second screen, locked to the board (D120;
`--tavle-x` sets where the second screen starts, default 1920).
There is **no login** (D159): the Windows user who started the app is the
user, and every change in the log carries that name. (The login of D121
only gave a false sense of security – whoever can start the app can reach
its files anyway – and may come back later.)

## Running the prototype

No admin rights, no virtual environment, and no scripts that group policy
can block (D61). Two steps:

```bat
:: one-time, from any terminal (installs to your user profile):
python -m pip install --user -r requirements.txt

:: start the app (from any directory):
python run.py
```

`run.py` prepares the database (seed import, then the files in
`data/import/`), opens the browser, and serves on <http://127.0.0.1:8000/>.
Stop with Ctrl+C. For presentations use `python run.py --demo` (fictional
staff; the demo roster covers four weeks from the Monday of the current
week). Preview any moment with e.g. `/display?date=ÅÅÅÅ-MM-DD&time=10:30`.

### The weekly routine (real mode)

1. Export from the HR system and save the file in **`data\import\`** — or
   upload it under «Datagrunnlag»:
   - **turnus** (Plan → «Utskrift fleksiplan»): `Utskrift_fleksiplan_….csv`,
     whenever a new or revised turnus exists — **with PersonID** in front of
     the name (the standard since November 2026; a turnus without it is
     refused with instructions);
   - **ukeplan** (Ajourhold): `Ukeplan_….csv`, one file per week, e.g. every
     Monday morning (re-exporting a week later in the week is fine — the
     newest wins);
   - **kompetansefil** (`.xlsx` or `.csv`, names first, one column per
     competency, ideally a PersonID column): it waits for review under
     Administrasjon → Ansatte og kompetanse, where names are linked and every change is
     shown before anything is applied. Day-to-day, edit competencies right in
     that tab instead.
2. That's it. The app picks files up within 30 seconds while it's open,
   moves them to `arkiv/` (or `avvist/` with a .txt saying why), rebuilds the
   roster, and shows on «I dag» and «Datagrunnlag» if anything is missing or
   odd — e.g. no ukeplan for this week, turnus running out, a new job title
   to classify, an unknown shift code.

3. **Partial leave and DX/AX:** a shift written as «A (PLB)» (partial leave)
   or a DX/AX code waits under Datagrunnlag → **Vakter uten fast tid** until
   its real time is entered; for partial leave the shift's usual time is
   offered to adjust. Absence and leave codes on their own («SE», «PLB») just
   mean the person is away – the app keeps no record of which code (D125).
4. **Adjust the plan** with the mouse: a day's plan opens as the printed
   grid, ready to edit («Tidslinje» and «Tidsblokker» are a click away).
   Drag a name to another row to move that half of the shift (a «Hele
   vakten» button follows to take the whole shift); double-click a name to
   swap places with someone for the whole day, make them the ansvarsvakt,
   report them away, change their working hours for the day («Endre
   arbeidstid» – kept as an Endring i vaktlisten with the shift code kept,
   so it outlives imports; «Tilbake til arbeidstiden i vaktlisten» undoes
   it) or lock/unlock them. On weekends and for the night crew – listed
   beside the plan, not placed in the grid – the names have the same menu
   (ansvarsvakt, away, working hours, on call). While dragging, rows they lack
   competency for turn red; small badges show too few (−1) or too many (+1)
   against Grunnbemanning; hovering a name lights the person up across the
   plan. **Fravær** is reported below the grid: who, from–to (quick buttons
   for the first/last hour or the whole shift) – no reason is stored. Only
   those hours come out of the plan; the rest stands, and a gap shows as −1.
   Every change is saved at once, locked against new proposals, and can be
   undone (↶ Angre, Ctrl+Z).
5. **Print the plan to hang up** (until the board screen is in place):
   «I dag» has **Skriv ut i dag** / **Skriv ut i morgen**, a day's plan has
   **Skriv ut**, and the week view has **Skriv ut uken** (one page per day).
   Each day is one landscape sheet – **A3** for the wall (switch to **A4**
   at the top if that is the printer at hand) – laid out like the old
   paper plan: Dagvakt | Mellomvakt | Aftenvakt across, each split at its
   rotation time, the rows of each zone down (worktables as rows of their
   own, under an «Arbeidsbord» header). Every name has its hours; the
   ansvarsvakt is in **red** while they hold it; kontrollsone is tinted blue. Beside the grid:
   the ansvarsvakt through the day, the night crew, utposter and «Diverse
   info». Weekends list the crew instead. A day that isn't published is marked
   **UTKAST**; the footer says when it was printed. Like the board, the
   sheet shows names, placements, times and Diverse info only (D123).

Nothing in `data/import/` or the databases ever reaches git (the repository
is public, D78); data older than 92 days is deleted automatically (D94).

Easiest way to open a terminal in the project folder: open the folder in
Explorer and type `cmd` in the address bar, or right-click → "Åpne i
terminal". For one-click startup, make a Windows shortcut (Ny → Snarvei)
with this target — shortcuts launch the whitelisted `python.exe`, so group
policy doesn't object:

```
"C:\Program Files\Python311\python.exe" "C:\...\Planlegger\run.py"
```

`start.bat` / `start.sh` do the same install-check + `run.py` for you, but
many org policies block `.bat` execution ("blokkert for gruppepolicy") — if
you see that, use `python run.py` as above; nothing is lost.

Tips for the hospital PC:
- **OneDrive**: mark the folder "Always keep on this device" (or keep it
  outside OneDrive) so sync never locks the SQLite database file. Avoid
  network drives (H:) — SQLite and network filesystems disagree about file
  locking.
- Rebuild data manually if needed: `python -m app.importer` (from the project
  folder) reloads the seed CSVs; `python scripts/make_demo_data.py` rebuilds
  the demo week.

## Checking that everything works

After a `git pull`, you can run the app's own checks (about 15 seconds,
no data touched – they use temporary copies):

```
python -m unittest discover -s tests
```

The last line should say **OK**. Among the ~160 checks: every page opens in
demo and real mode with a realistic mix of data (`tests/test_pages.py`),
and every place that counts shifts waiting for a time – menu, «I dag», the
week plan, Datagrunnlag and «Vakter uten tid» – gives the same number
(`tests/test_consistency.py`). If it says FAILED, don't use the new version;
send the output to whoever maintains the app.

## Start here

| Document | Contents |
|---|---|
| [docs/assessment.md](docs/assessment.md) | Proposed architecture, eligibility model, rotation framework, planning engine, roadmap |
| [docs/decisions.md](docs/decisions.md) | **Decision log** — everything settled, as referenceable D-numbers (superseded ones struck through) |
| [docs/open-questions.md](docs/open-questions.md) | **Open questions** — stable Q-numbers; currently Q20, Q27, Q40, Q45, Q49, Q54, Q55 |
| [docs/generic.md](docs/generic.md) | Can other departments use the app? What is already generic, what isn't, and a suggested order |
| [docs/how-the-planner-works.md](docs/how-the-planner-works.md) | How a suggestion is made: the optimiser's rules and score (D140), heavy-work counting, the weekly cap and target |
| [docs/architecture-review.md](docs/architecture-review.md) | R29: why the structure changed – DayProblem → planner → evaluator, migrations, measuring quality |
| [docs/fairness.md](docs/fairness.md) | Is the heavy-work measure right, and how fair is the planner over time? Research, risks, recommendations |
| [docs/access-and-board.md](docs/access-and-board.md) | Keeping admin screens off the public board on one PC: recommended setup |
| [docs/login.md](docs/login.md) | No login now (D159); the Windows login of D121, kept for if it comes back |
| [docs/smart-card-login.md](docs/smart-card-login.md) | Earlier assessment: logging in with the Buypass ID card directly (fallback) |
| [docs/contingency-rules.md](docs/contingency-rules.md) | Plan: every «when X, the app does Y» rule, which become settings and which stay fixed |
| [docs/source-data-findings.md](docs/source-data-findings.md) | What the source workbooks contain, how they were restructured, and how each flag got resolved |

## Repository layout

```
app/           FastAPI web app: db.py (schema, modes), importer.py (seed ->
               SQLite), hr_export.py (reads the turnus/ukeplan exports by
               structure), hr_import.py (inbox, roster building, findings,
               retention), competency.py (matrix, Excel in/out, name linking),
               applog.py (the app-wide log), domain.py (operational day, blocks, holidays),
               service.py (eligibility + view models), problem.py (the day as
               plain data), evaluate.py (what is wrong with a plan: the score),
               optimiser.py (the planner, HiGHS), planner.py (writes plans;
               the step-by-step fallback), checks.py (plan findings + intensity ledger),
               absences.py, demo.py (demo roster), main.py + templates/
               (Norwegian UI), static/app.css (all styling and design tokens)
data/source/   Original Excel workbooks, committed unmodified (provenance)
data/seed/     Editable master data as CSV — decoded from the workbooks.
               Source of truth for development; edit in Excel/LibreOffice,
               then run scripts/validate_seed.py and python -m app.importer
data/import/   Real HR exports (Plan/Ajourhold CSV) and, later, the Excel files
               managers edit — git-ignored except its README (repo is public, D78)
data/private/  The anonymiser's key and output — git-ignored except its README
scripts/       generate_fake_employees.py  (fictional identities, deterministic)
               import_competencies.py      (real competency matrix -> CSV)
               validate_seed.py            (consistency checks for data/seed/)
               anonymise_export.py         (data/import/*.csv -> anonymised copies
                                            in data/private/, run locally)
               anonymise_db.py             (the database -> data/private/anonymisert/, invented names,
                                            free text removed, leak-checked; key stays on the PC)
               make_demo_data.py           (demo roster + naive demo plan;
                                            NOT the planning engine)
tests/         Unit tests (python -m unittest discover -s tests); hr_fixtures.py
               builds synthetic exports in the real format
docs/          Assessment, decisions, open questions, data findings
start.sh/.bat  Convenience wrappers (blocked by group policy on some PCs)
run.py         Canonical launch: python run.py, from any folder
```

## Seed data overview

| File | Contents |
|---|---|
| `zones.csv` | The three zones + utposter |
| `functions.csv` | 14 functions with zone, role (`demand` / `rest` / `remainder` / `adhoc_zone` / `adhoc`), `active` flag (utposter parked, D39), `fill_priority` (which demand function the planner fills first) and `lead_codes` (shift codes that lead to the function: DK/DKK → DK/ansvarsvakt) — D109 |
| `competency_types.csv` | The competency catalog — decoupled from functions (D40), mirroring the competency sheet's columns |
| `function_competencies.csv` | Which competencies qualify for which function, with priority (handles DK/ansvarsvakt merge, uren fallbacks, the Sterrad split) |
| `function_intensity.csv` | Intensity windows per function and time of day — two tiers today: Kontrollsone 1.0, other heavy work 0.5; nights carry none (D50) |
| `planner_settings.csv` | Starting values for the heavy-work numbers: occurrence threshold/target/cap, ledger window (D51). Edited in the app under Administrasjon → Planregler (D108) |
| `staffing_demand.csv` | Required head-count per function/zone × hour (h00–h23), weekdays |
| `rotation_rules.csv` | Starting rotation time per shift category (11:00 / 16:00 / 18:00 / none, D35); edited under Planregler |
| `rotation_roles.csv` | What each function does at the rotation point (D146): `roterer` (uren sone), `reserve` (Arbeidsbord), `blir` (everyone else); edited under Planregler → Rullering |
| `function_modes.csv` | Per function × shift group: `navngitt` (default) or `etter_behov`; nights and weekends are all `etter_behov`, so only the ansvarsvakt is planned (D145); edited under Grunnbemanning |
| `rule_settings.csv` | Text-valued rule settings (D147): where the ansvarsvakt stands (`ansvar_posts`) and which shift groups may hold it (`ansvar_groups`); edited under Planregler → Ansvarsvakt |
| `shift_codes.csv` | The starting shift-code list (26 codes): kind (`vanlig` / `egen_tid` for DX/AX / `ignoreres` for DMT/DMK), times, category and the U-code flag that keeps utpost days out of SF planning (D55). The app's own list (Administrasjon → Vaktkoder, D103) starts from it; a CSV downloaded there can replace it |
| `opening_hours.csv` | Opening hours / period types per weekday |
| `weekday_rules.csv` | Per-weekday deviations (utposter — currently parked), structured from free text |
| `worktable_types.csv` | The 8 generic worktable types under Arbeidsbord/brikkelegging |
| `employees.csv` | **69 fictional identities** mapped (via `source_label`) to the anonymized competency rows; `works_at` marks SF vs. fast utpost staff |
| `employee_competencies.csv` | The **real** anonymized competency matrix: employee × competency, status `qualified`/`uncertain` |
| `employee_preferences.csv` | Per-employee allowlists of functions (admin-only information, D32) — fictional example |
| `employee_restrictions.csv` | Exemptions from heavy work / specific functions — fictional examples |
| `positions.csv` | Default rule per job title (planned normally / never on the functions); new titles are classified once in the app (D87) |

All assumptions are marked in `notes` columns with D/Q references — nothing
was silently guessed.

The files are semicolon-separated UTF-8 with a byte-order mark, so a Norwegian
Excel opens them in columns with æøå intact (D112). They are the **factory
defaults**: the app's live values are in the database, changed in the app
(D113). Look at them in Excel, but don't save from Excel or edit them on the
hospital PC — and never put real people's data in them (the repository is
public).

```bash
# regenerate fictional identities (deterministic, seed=42)
python scripts/generate_fake_employees.py

# re-import the anonymized competency workbook (requires openpyxl)
python scripts/import_competencies.py

# check all seed files for consistency after editing
python scripts/validate_seed.py
```

Requires Python ≥ 3.11; only `import_competencies.py` needs a package
(`openpyxl`).

## Glossary

| Norwegian (UI) | English / code | Meaning |
|---|---|---|
| Sone | zone | Uren, Ren, Steril (+ Utposter, currently parked) |
| Funksjon | function | A staffed duty/place within a zone — the unit people are placed on |
| Kompetanse | competency | First-class entity; functions accept one or more competencies with priority |
| Preferanse | preference | Admin-only per-employee allowlist of assignable functions |
| Fritak | restriction | Per-employee exemption from heavy work or specific functions — also the home of tilrettelegging (D56) |
| Grunnbemanning | staffing demand | Required head-count per function per hour |
| Rullering | rotation | The once-per-shift zone swap uren ↔ ren (11:00 / 16:00 / 18:00 by shift category) |
| Tungt arbeid / intensitet | heavy work / intensity | 0–1 scalar per function and time window; exposure limited per week |
| Vaktkode | shift code | e.g. `D` 07–15; categorized tidlig-/sen-/mellom-/natte-/helgevakt. A helgevakt code (H1/H2) on a weekday such as julaften is planned by its hours, or as Vaktkoder says (D163) |
| Mellomvakt | mid shift | Shift spanning both ordinary rotation points; rotates at 16:00 |
| Turnus | roster | Who works which shift code on which date (10-week base, repeats ~6 months) |
| Plan *(HR system)* | planned roster | The turnus export — planned shifts, a whole year per file |
| Ajourhold *(HR system)* | roster maintenance | The ukeplan export — the freshest changes (absence, leave), one week per file; wins over Plan for its week (D73) |
| DK/ansvarsvakt | (kept as-is) | Merged responsible-person function — always someone in charge |
| Utpost | outpost | CSSD work site elsewhere in the hospital |
| Fravær | absence | Affects supply only; never shown on the display (D46) |
| Utkast / publisert | draft / published | Only published plans reach the wall display |
