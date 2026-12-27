# Project V progress
Last updated: December 27, 2026 - owner update for the local mutation-test work of Blocks 49 to 101
## Where things stand
Research, tickets, paper auto, account/tax reports and fake drills pass offline checks. Local mutation-test work, Blocks 49 to 53 (not pushed yet): approval click handler caught by tests in 118 of 130 cases (Blocks 49, 50, 51, 52 caught 24, 84, 9, 1). Both cancellation checks that timed out in CI now fail in about 35 seconds. Groups that hit the time limit: survivors reran every selected test; two checks hung. Blocks 54 and 55: the cancellation sleep check was made repeatable and two more entry checks now fail by assertion.
Blocks 57 to 67 (not pushed yet): risk-controls 224/224; tax lots, accounting, reports 259, 295, 361 = 915/915 crash kills now fail by assertion (b59026b3, 3a756ec0, 1982e193); 33 survivors stay counted. Blocks 69-70: alpaca_executor _exit_step 169/169 crash kills now fail by assertion (46f8334a, 426b75e9, 4ba718c4); 68 survivors stay counted.
Blocks 72-75: all 183 _exit_step crash kills proved as assertion kills; 28 more survivors killed by new tests (35d4bc04); 42 survivors remain (11 equivalent, still counted).
Safety defaults unchanged: manual mode, paper trading, live trading off, no money movement.
Blocks 75, 82-84: _exit_step complete, 59 killed by assertion (35d4bc04, 26b5f271, 87bbddc3, 8d315b4e) + 11 equivalent (RULING B74, still counted). Blocks 85-87: _journaled_stop_repair complete, 90 killed by assertion (639ba3af, 8cb4066a) + 9 equivalent (RULING B87). Block 88: _submit complete, 48 killed by assertion (b225c2a5) + 8 equivalent (RULING B88). Blocks 89-90: AlpacaExecutor.enter complete, 152 killed by assertion (31d8e00a, c17ee305, 98fb2541, d62515a6) + 19 equivalent (Dec 24 ruling); ProtectionRecovery.enter complete, 2/2 killed (d62515a6).
Blocks 93-101: 9 clusters complete, 248 survivors cleared = 223 killed by assertion + 25 equivalent (Dec 27 rulings).
Block 93: AlpacaExecutor._repair_stop complete, 43 killed by assertion (7e7ce8c7) + 2 equivalent (50, 128). Block 94: backend.risk.relative_strength:assess complete, 42 killed by assertion (8282e3ec) + 2 equivalent (61, 62). Block 95: ManagedTradingStream._update complete, 37 killed by assertion (3a02ec25) + 0 equivalent.
Block 96: PortfolioSizer.__init__ complete, 29 killed by assertion (d00b2417) + 1 equivalent (85). Block 97: relative_strength.relative_return complete, 19 killed by assertion (15bb7383) + 1 equivalent (26). Block 98: PortfolioSizer.assess complete, 19 killed by assertion (5d6986ff) + 0 equivalent.
Block 99: policy.live_ceiling_reasons complete, 2 killed by assertion (43332bdc) + 16 equivalent (18-22, 29-32, 71, 96, 104, 123-126). Block 100: fundamentals._facts complete, 19 killed by assertion (4edef9de) + 0 equivalent. Block 101: ModeStore.resume complete, 13 killed by assertion (a7c0d8a4) + 3 equivalent (51, 52, 53).
Validation, split exits and readiness reporting pass offline checks. Readiness stays NOT YET: real evidence and drift are UNVERIFIED.
## What works now
From the vws-core folder in PowerShell:
- Read this page: `.venv\Scripts\python.exe -m vws progress`
- Preview a fake setup: `.venv\Scripts\python.exe scripts/dry_run.py --dry-run NVDA --offline`
- Guided configuration: `.venv\Scripts\python.exe -m vws setup`
Fake preview/replay keep your DB closed. Setup confirms saves; AI starts off.
## What's being built next
MUTATION_PASS6.md records pending cancellation, shared finalization and guard helpers.
Race/resume, backed-up migration and journaled protection checks pass locally.
Working BUY exits stay protected; independent entry veto prevents the RESUME bypass.
Approved sizing-context fix passes 7,296 exhaustive cases with no oversizing.
Final full CRO recheck refuses all six timed blockers before any broker send.
Native timing, safe frames and full survivor/missing-ID exports are implemented.
Dispatch-only pilot selects 6,201 IDs in 190 diagnostic batches; seed 39856462454.
## Waiting on you
Setuptools 84.1.0, filelock 4.2.1 and virtualenv 21.14.10: both audits clean.
Setup later needs paper broker keys and your CASH or MARGIN account type;
your Telegram bot/private chat; read-only Plaid checking credentials;
your FRED key and filing name/email; federal ST/LT rates and marked outside lots.
Check account security, notices, phone lock, carrier PIN and unused crypto.
Save the backup key in your password manager when setup shows it.
Setup stores keys in the computer's secret store; do not paste them here.
## Not checked yet
Real broker, bank, Telegram, FRED and SEC checks need setup.
Pilot: 14 infrastructure cases added, none removed; all 92 focused checks pass.
Normal and random: 6,737 pass each, 61 existing skips and four original perf cases.
Required coverage: 100%; 9,510 statements / 3,394 branches; zero missing.
Setuptools wheel: 224 Python files match tag; six metadata files plus one .pth extra.
Run 39856462454: 4,851 assertion kills; 5,162 exception-only results are excluded.
1,155 survivors (1,149 unlisted), one exported timeout and 4,298 missing exports.
All 24 risk proposals stay unapproved; kill rules and all 135 jobs are unchanged.
Amendment 02 "MANUAL_CSV path works": DEFERRED (user decision, Oct 8 2026).
Walk-forward speed is UNVERIFIED: 19 windows took 949.845 seconds without finishing.
Amended provenance passes; 2,122/6,201 pilot observations retained so far.
Your host protections, backups, real stop raises, tax forms and drill are unchecked.
No real trading edge or READY verdict has been established.
## Try this next
See SETUPTOOLS_SECURITY_BUMP.md: provenance, compiler scope and verification.
Verified security commit/push follows; hourly continuation collects the CI report.
Setup remains deferred; missing credentials never count as a pass.
## Safety status
ALPACA-only state. MANUAL_CSV refuses startup. MANUAL paper defaults; live is locked.
Live still needs paper history/report, account/tax completion, an emergency
drill, explicit host unlock, small limits, account protections, a READY verdict
and five healthy feed sessions. Halts keep held exits and protection available; lessons never apply themselves.
## Suggestions
DECLINED, owner Oct 8 2026: manual account evidence file. Purpose: fill CSV account/restriction gaps. Benefit: manual holdings/funding checks. Risk: input mistakes. Effort: adapter and tests. Not built; all safety limits stay.
