---
job: review-comments
purpose: how an agent writes review comments (drafts for the owner to approve) on someone else's pull request
updated: 2026-12-15
---

# Review comments

Owner feedback, 2026-12-15 (his words, condensed): a review comment should say why the problem matters to the maintainer
first, then enough of what is wrong to check it, then a proposal that has been tested. Not a list of line numbers.

1. **Impact first.** Open with why it matters to the maintainer: what breaks, for whom, and when. One or two sentences.
2. **Then the evidence.** Enough of the what to verify it in a minute: the file and line, the command or test that shows
   it, the output. Not a bare list of line numbers.
3. **Then a proposal, not an order.** The goal is to help the maintainer move forward fast. When a fix is clear, give the
   exact change (a GitHub suggestion block or a small diff), not only "could this do X?".
4. **Test the change before proposing it.** Apply it on the PR head in a throwaway clone with no credentials (no gh
   token, no SSH agent), run the relevant checks (tests, lint, render, the command), and say what you ran and what it
   printed. If you could not test it, say so and keep it a question.
5. **Iterate until the panel is quiet.** Run review panels on the draft until they stop finding problems.
6. **Post nothing without approval.** Drafts go to the owner; a comment, review or `/lgtm` on another person's PR needs him.

Shape of one finding:

> Impact: (what goes wrong, for whom).
> Evidence: (file:line, the command, the output).
> Proposal: (a suggestion block or diff), tested with (what you ran): (result).
