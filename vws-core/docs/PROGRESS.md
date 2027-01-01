# Project V progress
Last updated: January 1, 2027 - owner update for the local mutation-test work of Blocks 49 to 108
## Where things stand
Research, tickets, paper auto, account/tax reports and fake drills pass offline checks. Local mutation-test work, Blocks 49 to 53 (not pushed yet): approval click handler caught by tests in 118 of 130 cases (Blocks 49, 50, 51, 52 caught 24, 84, 9, 1). Both cancellation checks that timed out in CI now fail in about 35 seconds. Groups that hit the time limit: survivors reran every selected test; two checks hung. Blocks 54 and 55: the cancellation sleep check was made repeatable and two more entry checks now fail by assertion. Blocks 57 to 67 (not pushed yet): risk-controls 224/224; tax lots, accounting, reports 259, 295, 361 = 915/915 crash kills now fail by assertion (b59026b3, 3a756ec0, 1982e193); 33 survivors stay counted. Blocks 69-70: alpaca_executor _exit_step 169/169 crash kills now fail by assertion (46f8334a, 426b75e9, 4ba718c4); 68 survivors stay counted. Blocks 72-75: all 183 _exit_step crash kills proved as assertion kills; 28 more survivors killed by new tests (35d4bc04); 42 survivors remain (11 equivalent, still counted).
Safety defaults unchanged: manual mode, paper trading, live trading off, no money movement.
Blocks 75, 82-84: _exit_step complete, 59 killed by assertion (35d4bc04, 26b5f271, 87bbddc3, 8d315b4e) + 11 equivalent (RULING B74, still counted). Blocks 85-87: _journaled_stop_repair complete, 90 killed by assertion (639ba3af, 8cb4066a) + 9 equivalent (RULING B87). Block 88: _submit complete, 48 killed by assertion (b225c2a5) + 8 equivalent (RULING B88). Blocks 89-90: AlpacaExecutor.enter complete, 152 killed by assertion (31d8e00a, c17ee305, 98fb2541, d62515a6) + 19 equivalent (Dec 24 ruling); ProtectionRecovery.enter complete, 2/2 killed (d62515a6). Blocks 93-101: 9 clusters complete, 248 survivors cleared = 223 killed by assertion + 25 equivalent (Dec 27 rulings). Block 93: AlpacaExecutor._repair_stop complete, 43 killed by assertion (7e7ce8c7) + 2 equivalent (50, 128). Block 94: backend.risk.relative_strength:assess complete, 42 killed by assertion (8282e3ec) + 2 equivalent (61, 62). Block 95: ManagedTradingStream._update complete, 37 killed by assertion (3a02ec25) + 0 equivalent. Block 96: PortfolioSizer.__init__ complete, 29 killed by assertion (d00b2417) + 1 equivalent (85). Block 97: relative_strength.relative_return complete, 19 killed by assertion (15bb7383) + 1 equivalent (26). Block 98: PortfolioSizer.assess complete, 19 killed by assertion (5d6986ff) + 0 equivalent. Block 99: policy.live_ceiling_reasons complete, 2 killed by assertion (43332bdc) + 16 equivalent (18-22, 29-32, 71, 96, 104, 123-126). Block 100: fundamentals._facts complete, 19 killed by assertion (4edef9de) + 0 equivalent. Block 101: ModeStore.resume complete, 13 killed by assertion (a7c0d8a4) + 3 equivalent (51, 52, 53).
Blocks 103-108: 21 clusters complete, 162 survivors cleared = 121 killed by assertion + 41 equivalent (Boss rulings). Local test commits: ec348089, 3aa0789f, 16818b7b, 35a022de, a4636c81, 3cd3d52f, 664a97e7, 02c095cb, 9c7e0b61, 235e2fe0, 0f09c4c9, 36838e12, e32fbb74, 8dad1252, cf423c51, 231616fa, 7d282c4d, 6b60fd76, 1af4b6f3, 3863f625, 83c23bb4, 1d4ca4eb, 9f8ac782, 2c84f50b, 6165d6b7.
Block 103: ManagedTradingStream._run_forever complete, 9 killed by assertion (1, 2, 10, 11, 16, 17, 54, 55, 56) + 6 equivalent (12, 18, 22, 23, 24, 25); commits ec348089. Block 104: ManagedTradingStream.__init__ complete, 10 killed by assertion (9, 12, 13, 38, 39, 40, 41, 42, 43, 70) + 5 equivalent (31, 57, 59, 63, 64); commits 3aa0789f. Block 104: ModeStore.downgrade complete, 11 killed by assertion (2, 6, 9, 53, 54, 55, 56, 57, 58, 59, 60) + 4 equivalent (8, 43, 44, 45); commits 16818b7b.
Block 105: AlpacaExecutor.record_paper_cancel_semantics complete, 8 killed by assertion in Block 105 (10, 11, 14, 15, 29, 153, 154, 155) + 5 killed by assertion in Block 106 (40, 41, 96, 97, 107) + 1 equivalent (122); commits 35a022de, a4636c81, 3cd3d52f, 664a97e7, 235e2fe0. Block 105: AlpacaExecutor.cancel_unfilled_entries complete, 24 killed by assertion in Block 105 (3, 6, 7, 59, 60, 65, 66, 68, 71, 72, 73, 74, 76, 77, 78, 80, 81, 83, 86, 89, 91, 94, 105, 106) + 3 killed by assertion in Block 106 (111, 129, 166) + 5 equivalent (18, 25, 61, 70, 75); commits 02c095cb, 9c7e0b61, 0f09c4c9. Block 106: ComplianceFindingSink.record complete, 2 killed by assertion (2, 3) + 0 equivalent; commits 36838e12.
Block 106: assess_size complete, 2 killed by assertion (13, 14) + 0 equivalent; commits e32fbb74. Block 106: LoggingComplianceFindingSink.record complete, 3 killed by assertion (4, 9, 10) + 0 equivalent; commits 8dad1252. Block 106: PersistedPortfolioMarks.__call__ complete, 5 killed by assertion in Block 106 (23, 25, 26, 27, 28) + 4 killed by assertion in Block 107 (2, 3, 4, 5) + 0 equivalent; commits cf423c51, 7d282c4d.
Block 106: make_execution_client complete, 2 killed by assertion (20, 21) + 0 equivalent; commits 231616fa. Block 107: configure_execution_client complete, 8 killed by assertion (13, 17, 23, 24, 30, 55, 56, 60) + 1 equivalent (62); commits 6b60fd76. Block 107: ChiefRiskOfficer.evaluate_batch complete, 0 killed by assertion + 1 equivalent (27); no commit.
Block 107: tax.reports triage complete, 0 killed by assertion + 8 equivalent (save_report 44, 74; _csv 18; _cell 6; render_report 91, 92, 93, 195); no commit. Block 107: policy.require_live_limits complete, 2 killed by assertion (4, 5) + 0 equivalent; commits 1af4b6f3. Block 107: fundamentals._capital complete, 1 killed by assertion (28) + 0 equivalent; commits 3863f625.
Block 108: fundamentals._period complete, 3 killed by assertion (6, 8, 9) + 0 equivalent; commits 83c23bb4. Block 108: inspect_paper_cancel_semantics complete, 5 killed by assertion (65, 100, 103, 113, 114) + 0 equivalent; commits 1d4ca4eb. Block 108: fundamentals._debt complete, 4 killed by assertion (61, 62, 73, 79) + 0 equivalent; commits 9f8ac782.
Block 108: overlays.confidence_multiplier complete, 6 killed by assertion (8, 9, 12, 13, 14, 15) + 0 equivalent; commits 2c84f50b. Block 108: AlpacaExecutor._assert_live_raises complete, 4 killed by assertion (10, 16, 17, 18) + 0 equivalent; commits 6165d6b7. Block 108: tax.reports.annual complete, 0 killed by assertion + 10 equivalent (104, 109, 119, 190, 200, 210, 226, 242, 340, 346); no commit.
Rejected equivalence proposals were then killed by assertion: record_paper_cancel_semantics 40, 41, 96, 97, 107 in Block 106; PersistedPortfolioMarks.__call__ 2, 3, 4, 5 in Block 107. _run_forever_7 remains in the backlog. Five Push Batch 7 kills still need reconfirmation on the next CI: relative_strength.assess 66, 98, 194; relative_return 27; _update 42.
Validation, split exits and readiness reporting pass offline checks. Readiness stays NOT YET: real evidence and drift are UNVERIFIED.
## What works now
From the vws-core folder in PowerShell:
- Read this page: `.venv\Scripts\python.exe -m vws progress`
- Preview a fake setup: `.venv\Scripts\python.exe scripts/dry_run.py --dry-run NVDA --offline`
- Guided configuration: `.venv\Scripts\python.exe -m vws setup`
Fake preview/replay keep your DB closed. Setup confirms saves; AI starts off.
## What's being built next
MUTATION_PASS6.md records pending cancellation, shared finalization and guard helpers. Race/resume, backed-up migration and journaled protection checks pass locally. Working BUY exits stay protected; independent entry veto prevents the RESUME bypass. Approved sizing-context fix passes 7,296 exhaustive cases with no oversizing.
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
