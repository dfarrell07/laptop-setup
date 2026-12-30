---
job: review-comments
purpose: how an agent writes review comments on someone else's pull request, and how any reviewer writes a finding
updated: 2026-12-30
---

# Review comments

Owner feedback, 2026-12-15 (his words, condensed): a review comment should say why the problem matters to the maintainer
first, then enough of what is wrong to check it, then a proposal that has been tested. Not a list of line numbers.

1. **Impact first.** Open with why it matters to the maintainer: what breaks, for whom, and when. One or two sentences.
2. **Then the evidence.** Enough of the what to verify it in a minute: the file and line, the command or test that shows
   it, the output. Not a bare list of line numbers.
3. **Then a proposal, not an order.** The goal is to help the maintainer move forward fast. When a fix is clear, give the
   exact change (a GitHub suggestion block or a small diff), not only "could this do X?".
4. **Test the change before proposing it.** Apply it on the PR head in a throwaway clone with no credentials
   (no gh token, no SSH agent), within the shared rules' limit on others' code, run the relevant checks
   (tests, lint, render, the command), and say what you ran and what it printed. If you could not test it,
   say so and keep it a question.
5. **Iterate until clean.** Run review panels on the draft until nothing blocking is left, and fix the minor
   findings too.
6. **Post nothing without approval.** Drafts go to the owner; a comment, review or `/lgtm` on another person's PR needs him.

Shape of one finding:

> Severity: blocking | minor (internal findings only, not in a comment posted on someone else's PR).
> Impact: (what goes wrong, for whom).
> Evidence: (file:line, the command, the output).
> Proposal: (a suggestion block or diff), tested with (what you ran): (result).

## Reviewing someone else's pull request

- Raise only important, correct findings, so that the PR can move fast. Do not ask the author what you can find out
  yourself.
- Write impersonally and to the point, without pleasantries.
- A plain approval has no text, only `/lgtm` where the repository uses it; never write "LGTM" in words instead. Leave
  `/verified` to the PR's owner. Do not draft another approval while his earlier one stands, even after new
  commits.
- Review open, non-draft PRs; a draft only when he asks. Skip an inactive one unless that repository's PRs are your
  standing job. Leave merge conflicts to the PR's owner.
- To correct an earlier comment of his, draft an edit in place if nobody replied, else a new reply.
- Every reply you draft for him aims at understanding and speed: clear, not prescriptive, no more detail than needed.

On his own pull requests the shared rules apply: no `/lgtm` or `/approve` command in any comment, and a request for review
only as a draft that he approves.

## Writing any finding (reviewer panels, audits, scheduled reviews)

Owner feedback, 2026-12-25 (condensed): the same order applies to every review finding, not only comments on another
person's PR. Items 4 to 6 of the list above apply only to comments posted on another person's PR.

1. **Impact first:** what breaks, for whom, how likely.
2. **Then only what a reader needs to verify it:** the exact file:line, or the command or probe and its output. No story
   of how you found it.
3. **Then the proposal:** the smallest fix, and the test that shows it works.
4. **Blocking apart from minor.** Say which each finding is; list blocking ones first.
5. **One finding per item.** Do not fold two problems into one.
6. **Never pad.** No praise, no recap of the change, no filler. No findings is a valid answer: say "no findings".
7. **Say what you did not check**, in one closing line.
