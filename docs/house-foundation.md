# House and the shared project foundation

<!-- markdownlint-disable MD013 -->

Status: draft 1, 2026-12-15. This page starts in laptop-setup because the `house` repository did not exist yet; it moves to
`dfarrell07/house` (`docs/foundation.md`) once that repository does, and this file then becomes a pointer.

Goal: one design for "project repos" (health first, house second, travel and others later) that are private, on GitHub,
agent-first and shared by Daniel and Ewelina, so they stop drifting into different designs. Not a goal: a framework.

## 1. The pattern

A project repo is five things, always in the same places:

| Part | Where | Rule |
| --- | --- | --- |
| Agent contract | `AGENTS.md` (`CLAUDE.md` is one line: `@AGENTS.md`) | Short rules; every rule traces to an incident or a decision |
| Decisions | `docs/decisions.md` | Knowledge lives in git, never in agent memory. Handoffs are per session (`agent-handoff`), never tracked; what must outlive a session goes in decisions or the plan |
| Policy | `policy.toml` | One file says what may be tracked, what is sealed, which hosts agents may reach |
| Engine | `tools/check/` (Python, vendored; the few third-party packages, PyYAML in safe mode with a 1.2-style bool resolver and a duplicate-key check; schema checks are our own small code, not jsonschema, whose current releases need compiled wheels) | Hooks, seal, guard, lint; the same code in every repo |
| Data | plain tracked files, sealed `*.age` bundles, ignored working copies | T0 to T2 tiers, section 4 |

Lessons this is built from (evidence: health repository, 1332 commits since 2026-10-17; laptop-setup docs):

- **Policy as one data file beats rules scattered in code.** health's `policy.toml` (allow/deny globs, size cap,
  web allowlist, schemas) let the guard, the commit hook and CI share one truth. Keep it.
- **Hooks are the enforcement; the agent contract is the explanation.** health's `docs/security.md` "Limits" says the
  guard "catches accidents, not a determined agent". Design for accidents; do not claim more.
- **Guards by command-word matching cost the most.** Commit history shows many rounds of guard fixes (brace
  expansion, `make` overrides, redirects; "Guard: ..." commits). The foundation guard stays small: block by tool
  class and path policy, deny by default for network (a deliberate change from health's open WebFetch, decision 2026-11-04; house
  lookups get an allowlist), and rely on the agent sandbox rather than parsing shell. Hooks prevent accidents; they are not a
  sandbox, and health's standing sessions run in bypass mode, so no guard claim here is stronger than "accident prevention".
- **Review rounds found real bugs but also churn.** health's history has "Review round 13" style commits on prose
  skills. Gate: panel on code and policy changes; docs get one editor pass.
- **Concurrent writers need compare-and-swap, not locks.** health decision 2026-11-15/21: `make save` pushes only
  forward, git is the arbiter, a colliding save stops with nothing lost. Reuse as is.
- **Crash-safety.** health decision 2026-11-14: zero-byte loose git objects after a crash broke every run; set
  `core.fsync=committed`. Part of `make install`.
- **A published private repo is an incident.** health `docs/security.md` "Incident" (fresh repo, purge, rotate) is
  reusable text.
- **Handoff files rot.** health `docs/handoff.md` and laptop-setup `docs/handoff-*.md` carry dated snapshots; the
  foundation does not track them (see the table).
- **Agent permission modes must not be committed** (laptop-setup global rule); health already omits `defaultMode`.
- **Vendored, hash-pinned tooling over fetch-at-run** (laptop-setup `collections-dist/`, health
  `requirements-dev.txt` with hashes).
- **Copied config drifts.** The AI-trailer strip regex lives in three places and one copy already differs
  (laptop-setup `.githooks/commit-msg`, claude-skills `.githooks/commit-msg`, the global git template); markdownlint
  config is copied three times; commit conventions forked (laptop-setup "Scope: noun phrase" vs claude-skills
  conventional commits). These are the first things the template owns, with a sync-check test.
- **Avoid hash baselines for everything.** `*.sha256` files touch 119 of 978 laptop-setup commits and are a
  merge-conflict magnet (`docs/multi-machine.md` ground rule 1). Use them only where an attack on the file matters
  (the engine); one sanctioned entry point (`make`) matters more than hashing every script.
- **Agents must not need touch or sudo.** Split every action into an agent part and an owner-only part and record the
  latter durably (`docs/todo-here.md`, `docs/owner-todo.md`); a prompt an agent causes is a bug
  (`docs/prompt-free-agents.md`, the nine-hour `AskUserQuestion` freeze).
- **Keep the agent file small.** laptop-setup measured 6.3 of 17.5 KB of CLAUDE.md as material no agent acts on
  (`docs/agent-config.md` finding 6). `AGENTS.md` = what an agent acts on; the rest is linked.
- **Vault pain to design around** (`docs/shared-vault.md` "Platform notes"): scdaemon holds the card and breaks the age
  plugin silently; firmware 5.7 needs a PIN-protected TDES management key first; two different PINs (FIDO2 vs PIV);
  a removed key still opens old commits. The foundation's `make doctor` checks these first.
- **Trust anchor.** health's answer is per-computer approval: each computer keeps the recipients it approved, `make lock`
  refuses a key added elsewhere until it is approved there, and the owners compare a printed fingerprint (`docs/upkeep.md`
  Keys). laptop-secrets verifies signed history instead. Foundation default: health's approval plus fingerprint check,
  protected `main`, and optional signature verification. Git author names prove nothing and are not used.
- **Three age wrappers already exist** (health `seal.py`, laptop-setup `scripts/vault-*.sh`, claude-skills
  `private/private.py`). The engine's seal module replaces all three over time.
- Prior art: `notes-ai/repo-setup-skill/2026-06-03-145200.md` (parameterized scaffolding) and
  `notes-ai/laptop-setup/2026-05-28-repo-organization-research.md` (`~/src/<owner>/<repo>` layout).

## 2. Foundation shape: template plus vendored engine (a mix)

Options considered:

| Option | Verdict | Why |
| --- | --- | --- |
| Shared library installed from Git | rejected | Hooks run at commit time; a pip fetch there is a supply-chain and offline failure. A security-relevant guard that changes under you is worse than one you pin |
| Plain GitHub template repo | rejected alone | Copies never update; this is exactly how health and laptop-setup drifted |
| Generator with update (copier) | chosen for scaffolding | `copier copy` creates a repo; `copier update` replays the template diff with a three-way merge, recorded in `.copier-answers.yml` (template URL + commit) |
| Submodule or subtree of the engine | rejected | Hostile to worktrees and to agents; hidden state |
| Monorepo of all projects | rejected | Different recipients, different sensitivity (health vs house); one leak scope |

So: `dfarrell07/repo-foundation` is a **copier template** whose payload includes the **engine vendored into each repo**
(`tools/check/`, `.githooks/`, workflows, Makefile core, doc skeletons). Each project owns `policy.toml`,
`AGENTS.md` project rules, and its own `tools/<project>/`. Drift is visible: `make foundation-status` compares the
vendored engine's hash with the template commit; `copier update` brings changes as a reviewable diff. The template is our own
(`_tasks` run code: never `--trust` another); updates need a clean tree, tagged template
versions and `--conflict inline`, then the gate; `foundation-status` compares a manifest of file hashes. The engine has
its own tests, and the template CI instantiates a throwaway project and runs its gate.

Build order: (1) this design; (2) `house` created by hand with the intended layout; (3) extract the generic parts of
health's `tools/check` (policy, git, seal, hooks, lint, newrepo) into the template, using health's tests as the
specification; (4) re-point house and then health at the template with `copier update` PRs. Step 3 happens only after
house shows which parts are really generic.

## 3. Repository layout (house)

```text
house/
  AGENTS.md  CLAUDE.md  README.md  policy.toml  Makefile
  .copier-answers.yml           # template commit
  .githooks/  .github/workflows/
  tools/check/                  # vendored engine (identical across repos; its installed hash manifest is the drift check)
  tools/house/                  # project code: validators, exporters
  schemas/                      # JSON Schema for every spec file kind (versioned)
  docs/                         # foundation.md, decisions.md, spec-format.md, security.md, upkeep.md
  houses/
    oak-island/                 # one directory per house; ids are slugs, never addresses
      house.yml                 # id, name, schema_version, units policy, states index
      spec/                     # as-built spec: plain, tracked (section 5)
        site.yml  structure/  rooms/  systems/electrical.yml  systems/water.yml  contents/
      states/                   # future states and change sets (section 5)
      sealed/human.age          # identifying and sensitive data (YubiKeys + recovery only)
      sealed/human.recipients   # public age keys for that bundle
      sealed/agent.age          # only what agents need (YubiKeys + the agent key)
      sealed/agent.recipients
      # originals (photos, scans, manuals) live outside the checkout (`$HOUSE_ORIGINALS`), never tracked, denied to agents
```

Multiple houses from day one: nothing outside `houses/<id>/` names a house; each house has its own recipients so a
sealed parts can have different audiences (a bundle's own `.recipients` file; no repo-level default, so nothing is
opened by accident). The plain tier is one leak scope per repository: a house shared with a different audience gets its
own repository from the same template. Tools take `HOUSE=<id>` and default to the only
house present.

## 4. Data tiers and encryption

| Tier | Holds | Where | Who/what can read |
| --- | --- | --- | --- |
| T0 plain | schemas, tools, geometry and systems of the spec, decisions, change sets | tracked, plaintext, in the private GitHub repo | everyone with repo access. Outside review panels get code, schemas and the fixture house only, never `houses/<real-id>/` (a delegate prompt rule plus a path check) |
| T1 sealed | address, parcel and account numbers, alarm and door codes, contacts, insurance, photos and scans index | `sealed/*.age`, age-encrypted | holders of an enrolled YubiKey; the agent bundle also the agent key |
| T2 manager | logins, the manager's own recovery codes, the agent key itself (never the age recovery identity) | Bitwarden tiers designed by the Gym Swim session (`docs/agent-vault.md`, branch `agent-vault-design`, not final) | humans; agents only through `agent-cred` |

Why geometry is T0 and not sealed: reviewable text diffs of the spec are the point (change sets, CAD export). Sealed,
never plain: address, georeference (latitude/longitude, true-north angle, elevation above sea level, the lot outline), and
security-relevant kinds (alarm, cameras, safe, valuables, access points and their codes). Slugs must not be place names
(`oak-island` is a working label; the schema check warns on it and the rename is cheap before any data exists).
Exporters add georeference only to sealed exports. The scan for sealed-only fields reuses health's identifier list idea. The
tracked-file policy (health's `[files] allow/deny`) rejects address-like and code-like fields from T0 by schema
(fields marked `sealed: true` in the schema may not appear in plain files).

**Mechanism: age, no custom crypto.** Same as health and laptop-secrets: `age` with `age-plugin-yubikey`, one
recipient line per key in a tracked per-bundle `sealed/<bundle>.recipients` file, so keys are added or dropped independently.
Sealing needs no
secret; opening needs a YubiKey (PIN and touch).

**Key management and recovery (designed for loss):**

1. Enrolled recipients: Daniel's primary and spare YubiKey, Ewelina's primary and spare (her choice whether she
   holds a key; open question, section 8), plus one **recovery recipient**: a plain age identity generated once on
   an offline machine, passphrase-encrypted (`age -p -a`) and printed on paper; the passphrase is memorized or kept apart from it,
   never in the manager. `agent.age` deliberately has no recovery recipient (rebuilt from `human.age`). It is never stored in any
   password-manager
   tier, so a manager breach cannot open `human.age` (the agent key, which sits in the manager, opens only `agent.age`). Keep
   copies in two places away from the house (a bank box, a
   relative), and test a restore yearly, offline. No single lost key locks anyone out.
   PIN and touch are properties of each key's age slot: `make add-yubikey` sets PIN once and touch always explicitly.
   A key added to `recipients` is approved per computer (health's `make lock` refuses it until `FORCE=1`, with a
   fingerprint comparison); the approval list is kept outside the repository's tracked files and outside agent write access (deny
   rule), and author names are never the trust anchor. Removing a key needs no force switch; accepting an added key names its
   fingerprint.
2. Add a key: plug in, `make add-yubikey`, `make lock` (health's `docs/upkeep.md` Keys). Lose one: delete its line,
   `make lock` (removal never accepts an unapproved addition). Old ciphertext in git history still opens with the lost key, so a
   lost key also means rotating
   whatever secrets the bundle held (door codes), not only re-sealing.
3. Owner-only steps (enrollment, recovery generation, key removal) are never agent steps; they are written for Daniel as
   `make` targets plus `todo-here` entries.

**Agent access, least privilege and revocable.**

- Default: agents see T0 only, in every checkout and on hosted sessions.
- Agents that need sealed data run on a records machine where a human unlocked **only `agent.age`** into ignored working
  copies (health model, sealed on commit). `human.age` is unlocked only while no agent session runs, enforced on the records
  machine by `make unlock-human`
  refusing while agent processes exist, autostarted sessions held back until `make lock-down` has run, and a deny rule
  on the plaintext paths. Agents run as the same user, so this is accident prevention, not isolation. Session logs keep plaintext,
  so `docs/security.md` carries health's "session logs" caveat
  (`cleanupPeriodDays` 14 or less), and `make backup`/`restore` for `private/` originals are ported from health.
- **Agent bundle** (may be empty): only data an agent needs lives in `sealed/agent.age`, readable by an **agent age key**
  that sits in the agent tier (`agent-cred`, Bitwarden Secrets Manager project `agents` per the Gym Swim design). The key reaches disk,
  environment and session logs when used. Revoke: drop the recipient, re-seal, and rotate every secret `agent.age`
  held (old versions in history stay open to the old key). The agent never holds the YubiKeys' access, and never
  sees `human.age`.
- No agent enrolls hardware or reads the T2 personal tier; hooks make an accident unlikely, and the agent tier is the
  only manager access an agent has.
- Bundles are single-writer (one records computer, like health's `make save`); no merge of `*.age` is defined.

## 5. Specification model (future CAD, Unreal, versioned futures)

Chosen: **text YAML files, SI units written explicitly, stable ids, validated by JSON Schema**.

- **Format.** One concept per file, YAML (comments allowed, diffs per line, no custom parser). Rejected: IFC/STEP as
  the authored form (open ISO 16739 but poor for diffs and hand edits; it is an *export* target), FreeCAD/Revit/SketchUp
  binaries (opaque to git and to agents), a database (not reviewable), GeoJSON alone (2D, no systems).
- **Units are in the value.** `width: 0.91 m`, `circuit: 20 A`, `flow: 8 L/min`; each schema field declares one
  dimension (length, current, flow) and a validator checks dimension, not just syntax. The value is kept **as written**
  (`36 in` stays `36 in`, so an imperial build loses nothing) and SI is derived; the unit parser is custom code with
  tests. Rejected: bare numbers with a file-level unit (lost on copy). Open alternative, decided before the first
  schema: unit-suffixed keys (`width_mm: 914`); chosen against because mixed units per field are legitimate.
  Files are YAML 1.2 loaded with `safe_load`, with the schema forbidding bare `no`/`on`/sexagesimal-looking scalars.
- **Stable ids.** `<kind>-<slug>` (`rm-kitchen`, `wall-n-01`, `cir-07`, `fx-sink-kitchen`), unique per house, never
  reused or changed. Cross-references use ids only. IFC GlobalIds are derived (UUIDv5 of the house's fixed `uuid` in `house.yml` +
  element id, so renaming the slug changes nothing), so
  re-exports and re-imports keep identity. Rejected: UUIDs everywhere (unreadable diffs).
- **Also modelled from the start** (exporters later): levels, slabs, roofs, stairs, ceilings and sloped heights,
  foundations, sill and head heights, door swing and handing, explicit room outlines, materials and appearance
  references.
- **Geometry** is parametric and relative: a local origin, project north and relative elevations per site and per level
  (the transform to real-world coordinates is sealed; `site.yml` in plain `spec/` holds only local frames),
  walls as centerline polylines with thickness and height, openings placed by offset along a wall, rooms by bounding
  walls. Enough for generated plans, IFC and glTF/USD solids without storing meshes. Meshes and scans are originals in `private/`,
  referenced by id and hash.
- **Systems as graphs**: electrical (service, panel, breaker, circuit, device, load in W) and water (supply, valve,
  pipe with diameter and material, fixture, drain, fall) as nodes and edges, so checks are graph checks.
- **Contents** are items with id, kind, dimensions, a `place:` (room + local coordinates or a surface id) and a
  catalogue reference, so arrangements can be generated and collision-checked.
- **Exports** (generated, never edited, git-ignored or in `build/`): IFC4 (ISO 16739-1:2018; 4.3 a later option, via
  IfcOpenShell as a pinned optional dependency), DXF/SVG plans, glTF and USD for Unreal (its glTF and USD importers; IFC
  only where the engine version supports it, to verify), CSV bills of materials. Exporters live in `tools/house/` and
  are tested on a fixture house.
- **Versioned future states and change sets.** `states/<state-id>/state.yml` names a base (as-built, git tag, or another
  state) and lists change sets in order; `states/.../changes/<cs-id>.yml` holds operations by stable id (`add`, `set`, `remove`,
  `move`), each recording the value it expects so applying fails on a mismatch (compare-and-swap, as in `make save`),
  plus `intent`, `rationale`, and `checks:` it must pass. Applying yields a derived spec, never stored. Git tags
  mark real-world milestones ("as-built 2026-12"). Rejected: a git branch per future (cannot compare many futures
  side by side), a full copy per state (drift), JSON Patch by path (breaks when files move; ids do not).
- **Physical checks** run on the derived spec: structural span and opening rules, clearances and door swings, egress,
  circuit load vs breaker, panel capacity, pipe sizing and fall, plus *implications* (what else a change touches via
  the id graph). Code compliance is flagged as "needs a professional", never claimed.
- Deferred, not blocked: building these now is out of scope; the layout, id and unit rules are what must not change
  later. A `schema_version` in every file lets migrations be scripted, rewriting change sets and states with it.

## 6. Agent workflow (all repos)

- `AGENTS.md` first, `CLAUDE.md` = `@AGENTS.md`; no `defaultMode` committed.
- Commits: `--signoff`, no AI attribution, no sensitive facts in messages or branch names (health rule 9).
- Gates: `make gate` = lint + tests + policy check, the same in hooks and CI; CI uses SHA-pinned actions and hash-locked dev
  requirements (health `lint.yml`).
- Review: delegate panel (`--diverse 3`) and an opus reviewer on code/policy changes; panels receive structure and code,
  never sealed or private data and never real house geometry (a fixture-only worktree or export, not a path filter); findings are
  leads to verify.
- Branch protection on `main`; merge after panel and green CI; linear history.
- Handoff via `agent-handoff`; durable decisions in `docs/decisions.md` with a date and owner.

## 7. Plan

1. This page, reviewed and merged in laptop-setup. 2. Create private `dfarrell07/house` with sections 3, 4 and 6 (no
   sealed data yet), the schemas for the spec kinds and a fixture house; move this page. 3. Foundation template
   extracted from health's engine (section 2). 4. Health PRs, each small and gated by health's own `make lint` and `make
   test`: policy and docs conventions first (no code), then engine pieces as `copier update`. Health has its own
   active sessions: coordinate with them before touching it.

## 8. Open items for the owner

- Does Ewelina hold her own YubiKey(s) from the start? (Her choice; asked through Daniel.)
- Enrollment of the recovery recipient: Daniel's offline step, to be written once the target exists.
- Agent tier design (Gym Swim) is not final; section 4 T2 follows it, nothing here depends on its details.
