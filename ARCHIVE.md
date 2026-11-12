# eulen-backend branch archive, 2026-11-12

On 2026-11-12 every eulen-backend branch except `main` was removed (repository consolidation). The refs below held commits that `main` does not contain, so they are kept here instead of being lost.

- **Evidence branches** (`calibration-`, `reservation-`, `activation-`, `workload-evidence/<run id>`) are what CI commits after a paid run (`OPERATIONS.md`: the evidence leaves the runner as a commit, not an artifact). "On main" means every file the run wrote is on `main` byte for byte. "Superseded" means a later run or record replaced at least one of those files, and this commit is now the only copy of the run's own output.
- **`plan/wp-s-part2-surfaces`** was a local branch carrying the WP-S part 2 plan (`EULEN_WP_S2_SURFACE_PLAN.md`). That work shipped in #94–#97; the plan was never merged.

Every other removed branch was fully contained in `main` and needed no archive.

Every ref below is a parent of this commit, so `git fetch origin tag archive/2026-11-12-consolidation` retrieves all of
them. To restore one as a branch: `git branch <name> <tip>`.

| Former ref | Tip | Date | Subject | Status |
|---|---|---|---|---|
| `activation-evidence/42761682558` | `599761dc79628969fd307dc160eb0ac49f0340d1` | 2026-11-10 | Activation evidence 42761682558 at b9206560673912c11b08553dc172929699f3cdc7 | On main |
| `activation-evidence/42764194936` | `1c1d6a95a7073a3220abd50ca57756fc1e898d16` | 2026-11-10 | Activation evidence 42764194936 at deb3e2caeb76279f130ff08b04ed93be50d2876d | Superseded (1 of 2 files on main) |
| `activation-evidence/42767874486` | `9f19222266aa42582cde452a0e3c6c5056276a89` | 2026-11-10 | Activation evidence 42767874486 at de36d565042c1b66a61f71041c63a4113b885365 | Superseded (0 of 1 files on main) |
| `activation-evidence/42774020730` | `9254c9931ad43e8e368872a1dcfd92fe2260ff2a` | 2026-11-10 | Activation evidence 42774020730 at 28cd0985f1cf72670529444f477d5d0a5e54b2bb | Superseded (0 of 3 files on main) |
| `activation-evidence/42777893388` | `63a1e845bbbe41958744bfe7250f0520f88db1c9` | 2026-11-10 | Activation evidence 42777893388 at 4a1678e5d61c300b859c545f7f5b8edb53c74682 | Superseded (0 of 3 files on main) |
| `activation-evidence/42780956879` | `5675f704c68c71893dcd59550300af771264f7be` | 2026-11-10 | Activation evidence 42780956879 at 6007d12459aa431c484d0118b3bd366b08e3b390 | Superseded (0 of 3 files on main) |
| `activation-evidence/42785460564` | `4c742efbe34545916afd16e07b05455dd4b2cf58` | 2026-11-10 | Activation evidence 42785460564 at 37aa7b751b288169a112f4839a31c3ca10693ffd | Superseded (0 of 3 files on main) |
| `activation-evidence/42792169384` | `f65a63067a4825d72263da91d3c16565d9cd8316` | 2026-11-10 | Activation evidence 42792169384 at 6512872f9a260dd9352ab911188626d7591f5907 | Superseded (2 of 3 files on main) |
| `calibration-evidence/42541802706` | `3209937da721e3c179bceac37a6ec8bdbb289ac7` | 2026-11-09 | Hold calibration run 42541802706 at 42dc14821f71f64a41ae7036f30d45271e9fdb56: measure, derive, check | Superseded (0 of 5 files on main) |
| `calibration-evidence/42558779244` | `346c1248e707873ddea9820a930892e239cb3b17` | 2026-11-09 | Hold calibration run 42558779244 at 9aa36cf35ef5b1bfb62742c6360daa2dc8771e34: measure, derive, check | Superseded (0 of 5 files on main) |
| `calibration-evidence/42795630635` | `f6f42ae6d30cc3b4a0c1ba6048a182cc2a64fab7` | 2026-11-10 | Hold calibration run 42795630635 at 6512872f9a260dd9352ab911188626d7591f5907: measure, derive, check | Superseded (0 of 4 files on main) |
| `calibration-evidence/42803595322` | `963143d05d89f818612b7f8a3ac0027a28f9d41d` | 2026-11-10 | Hold calibration run 42803595322 at 32d464989cfc6f0300cec37b0895e209df009967: measure, derive, check | Superseded (0 of 4 files on main) |
| `reservation-evidence/42537274896` | `d9eb603395b7654d00a83b0d8b8b730ad10defeb` | 2026-11-09 | Reservation probe run 42537274896 at c623080a3845311149a9e69dce7334a0a44fe455 | On main |
| `reservation-evidence/42540129080` | `72390e9e53e1cf836834ddaa8db89b5ee6814b4b` | 2026-11-09 | Reservation probe run 42540129080 at 5465d71d5b8f76149f98b847c058eadc33c19bcb | On main |
| `reservation-evidence/42543546485` | `65b99c38ebabf8a4ffa89635364fde22e9932e6b` | 2026-11-09 | Reservation probe run 42543546485 at 42dc14821f71f64a41ae7036f30d45271e9fdb56 | On main |
| `reservation-evidence/42548144907` | `fa12e08360b7593bff856081f7a41f83f49c6cd7` | 2026-11-09 | Reservation probe run 42548144907 at 42dc14821f71f64a41ae7036f30d45271e9fdb56 | On main |
| `reservation-evidence/42551439087` | `972697d6161b1f6ac94a5c81780072f2b24a70b0` | 2026-11-09 | Reservation probe run 42551439087 at 42dc14821f71f64a41ae7036f30d45271e9fdb56 | On main |
| `reservation-evidence/42761682558` | `1b948903609e6a1a04cc8f6f6fc7347fefdb695f` | 2026-11-10 | Reservation probe run 42761682558 at b9206560673912c11b08553dc172929699f3cdc7 | On main |
| `reservation-evidence/42795630635` | `3296ab2082398bdf1cc10fe15a99ed723803bee6` | 2026-11-10 | Reservation probe run 42795630635 at 6512872f9a260dd9352ab911188626d7591f5907 | On main |
| `reservation-evidence/42816853084` | `d13f0212b24227e19de04ace2896dea8fd418a8a` | 2026-11-10 | Reservation probe run 42816853084 at a9ac3a49eb5b637ea52b7152cefa36a14a3e8dd7 | On main |
| `reservation-evidence/42817983471` | `d16f6e312506441802deacd0ccaa303381fa92b7` | 2026-11-10 | Reservation probe run 42817983471 at 78814b4820df35d1c1292c155b2b54cd47624824 | Superseded (0 of 2 files on main) |
| `reservation-evidence/42820671016` | `0171c88517a1dbf5b4af7b70e596d7897fe860cf` | 2026-11-10 | Reservation probe run 42820671016 at d30c5172c41146df65444b10a3c585faa17c34b8 | Superseded (0 of 2 files on main) |
| `reservation-evidence/42825727336` | `d676d388b063dbc92fe82a1d9afdfd7447b16ad1` | 2026-11-10 | Reservation probe run 42825727336 at 40a32fb8f95ae41903e6316005a96e2f8b7f798f | On main |
| `workload-evidence/42806570561` | `31056477871f7869baa0b5b1aef6bb766225b0ac` | 2026-11-10 | evidence(research): paired workload 42806570561 [skip ci] | Superseded (0 of 1 files on main) |
| `workload-evidence/42811009575` | `fdcd71ddbf2ea0ebcae0c744ec9c285fd3851636` | 2026-11-10 | evidence(research): paired workload 42811009575 [skip ci] | On main |
| `plan/wp-s-part2-surfaces` | `ec52490337aef033f2b0096eb2ee8128d3a195b1` | 2026-11-01 | [skip ci] docs(monolith): WP-S2 plan addendum — local test reality, one paid dispatch, S2c hardening, route/OpenAPI tool, env.py guard | Plan for shipped work, never merged |
