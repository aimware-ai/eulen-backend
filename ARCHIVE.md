# eulen-backend branch archive, 2026-12-18

On 2026-12-18 the answer-generation evidence branches were removed from `origin` (repository cleanup). Each one holds the output of a paid CI run that `main` does not wholly contain, so they are kept here instead of being lost.

- **`answers-evidence/<run id>`** is what the `answer_generation` job commits after every paid step (`OPERATIONS.md` §32.45; `.github/actions/answers-checkpoint`). "On main" means every file the run wrote is on `main` byte for byte. "Superseded" means at least one of those files differs from `main`, and this commit is now the only copy of the run's own output.

Every other branch removed that day was fully contained in `main` and needed no archive.

Every ref below is a parent of this commit, so `git fetch origin tag archive/2026-12-18-consolidation` retrieves all of
them. To restore one as a branch: `git branch <name> <tip>`.

| Former ref | Tip | Date | Subject | Status |
|---|---|---|---|---|
| `answers-evidence/49020994998` | `f111cbdb8c0f069f796326720270e2055467e8bc` | 2026-12-12 | Answer generation run 49020994998 at e06ee56380a26dc7de111a840d4480e71b93f234: vectors, answers, judgments | Superseded (0 of 2 files on main) |
| `answers-evidence/49022406516` | `2adee6c1b82abb2a9b36922bc9877f31ef2d34cb` | 2026-12-12 | Answer generation run 49022406516 at 3d46cdfd95e2e92675ab248b0eb54ce37314c70d: vectors, answers, judgments | Superseded (2 of 14 files on main) |
| `answers-evidence/49891074186` | `53bb274950e0c827eea68e67a49fe1253cb3535b` | 2026-12-16 | Answer generation run 49891074186 at 1bf2859eb2ff624b7cd4278980bb51897572fc4c: vectors, answers, judgments | Superseded (1 of 2 files on main) |
