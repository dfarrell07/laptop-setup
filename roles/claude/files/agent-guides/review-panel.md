---
job: review-panel
purpose: running a review of non-trivial work: who sits on the panel, what each round gets, how disputes are settled
updated: 2026-12-30
---

# Review panel

- A delegate panel (`--diverse 3`) plus one built-in reviewer on the model delegate names. Repeat until clean, with no
  limit on rounds. (When delegate says your own week is nearly spent, no built-in reviewer: the shared rules.)
- Take as many different model views as you can: the newest Opus, Gemini and Astra first, then older Opus, Sonnet,
  older Sonnet and Haiku, added even when the newest can all run. Reviewers never see each other's findings. When a model
  cannot run, substitute another and say which models really ran and which were missing.
- Astra, the 6.3 models and others that think differently from Claude are open for any review on `codex:personal` (a Pro
  pool), not only Jira-linked work (owner, 2026-12-30).
- Clean means nothing blocking: fix findings the reviewers rated minor without another round, once the repository's
  checks pass. From round 2, give reviewers the earlier findings and the fixes, not the whole change again; review every
  fix beyond those for minor findings before merging it. Test as much as the repository's rules allow.
- Reviewers' views count as much as yours, built-in ones included: running one gives you no deciding vote. Fix each
  finding or dispute it. The next round lists every finding with what you did (fixed, or disputed and why).
- Never tell reviewers not to raise something or call it settled on your own judgment. The owner's decision, or a written
  rule older than the change, can settle a point: quote it in that list, where they may contest that it applies.
- Aim for agreement: give each reviewer the finder's argument beside yours and ask for its view; silence is not a vote.
  A finding counts as its finder's view until the finder withdraws it.
- If still split after that exchange, the majority of stated views decides, yours counting as one, and a tie keeps the
  finding. A security or data-loss finding still held goes instead to a fresh `--kind audit` panel with both arguments,
  whose majority, without your vote, decides (a tie keeps it).
- A dispute over a finding its reviewer rated minor needs no extra round. Report what was disputed and how it ended.
- Each panel prompt states the finding form (impact, evidence, proposal) in its own text.
