# Can I use this review?

The request receipt tells you a job entered the queue. To find out how it ended, look it up and check which version of your work the reviewer saw. The steps here only read information. Applying a review or sharing a file is a separate choice.

Use the request number from the queue receipt. On the branch you intend to review, run the following in PowerShell.

    $head = git rev-parse --verify HEAD
    agent-notes review show 123 --expect-head $head --json

Replace 123 with your request number. A different head returns an error. Also check the project. Use --expect-base with the full merge-base SHA from the original request output (`base.sha`) for a two-sided check. The tip of the base branch can differ. Without the option, show describes the original review even if your checkout has moved.

| Observation | Meaning and next step |
|---|---|
| REVIEW_PLATFORM_UNSUPPORTED on local Windows | Nothing was sent. Use an already approved Linux or Mac worker with `--on WORKER`. Explicit choice takes precedence over AGENT_NOTES_REVIEW_VM. |
| Timeout | The job might still finish. Inspect the existing request before considering another launch. |
| queued, claimed or replied | These describe message delivery. A reply can contain an error. |
| execution failed | Read the error code and correct the cause before retrying. |
| execution conflict | Hold the result. Inspect the target, attempts and competing messages. More than eight replies also require manual inspection. |
| evidence unchecked | Use show for a journal check. Older replies may display historical findings when the project, subject, revisions and stored file still agree. Treat these as reading material only. A missing or refiled subject can prevent display. |
| evidence missing, unavailable or mismatch | Hold the result. Check the store, subject, commit and artifact. |
| evidence matched | Read the verdict and recommendation. A store_only recommendation records findings only. Any transition is a separate command with its own eligibility and independence checks. A change request still needs attention. |

When you receive a review, use the request number, project and both commit IDs together. A newer dispatcher also stores the request number inside the review itself. A work-item review from an older worker may match both commits yet lack that number. You can read its findings, but you cannot establish which request produced them. Briefs already carry the request number in the subject. A disagreement about the work item, model, target or stored result is a reason to pause. Keep both receipts when reporting a disagreement.

For scripts, examine `outcome` from **show**. Require the expected project and commits, `execution == "succeeded"`, `evidence == "matched"` and an explicit verdict. Checking the exit code, reading the message or taking an older verdict from the raw artifact can mistake a successful lookup for agreement. A matched result can still request changes.

The JSON field `outcome` version 1 appears on request, show and individual list entries. Older fields including status remain available. A successful command reports a successful lookup or delivery. Only show returns a verified verdict, after comparison with the journal. Existing work-item transitions enforce their own rules. A message body is peer content and cannot grant permission. The normal text views leave out that raw message. The JSON reply and the original mailbox delivery still contain it. In particular, an older worker may suggest a command that would change a work item before the evidence has been checked.

If you see `REVIEW_ATTEMPT_CONFLICT`, the journal already knows that review. A new request number alone does not start another review of the same work with the same model and prompt. Check the earlier request and its attempt first. If an old review lacks the request number, retain it as historical evidence. Repeating the request cannot supply the missing connection. A genuinely revised change can be reviewed on its new commit.

## Share one file with another checkout

Use a trusted checkout and a local baseline that represents shared history. The following PowerShell example produces a small record to copy into an existing work item.

    $ref = agent-notes evidence create --project atelier --baseline refs/remotes/origin/main --rev refs/remotes/origin/main --file review.md --json
    if ($LASTEXITCODE -ne 0) { throw "Hold the handoff and inspect the reference." }
    $ref | agent-notes evidence verify --project atelier --baseline refs/remotes/origin/main --json

The baseline accepts HEAD, a full commit ID or a fully qualified ref. Use the remote-tracking ref in both checkouts for shared work. A local commit ahead of that baseline fails the check. An ambiguous origin/main shorthand is refused.

The receiver must repeat verification in its own checkout with its own trusted baseline. Omit `--project` only when the checkout folder name matches the agreed project slug. The explicit slug is an operator assertion. No project database or network lookup establishes repository ownership. A stale tracking branch or shallow clone can leave a genuine reference unverified.

Verification accepts one UTF-8 JSON object up to 8192 bytes. It checks a commit, ancestry, a literal repository-relative regular file and the local blob ID. It ignores working edits and does not execute file contents. A nonzero exit holds the handoff. The JSON error detail contains the reason. Preserve the original reference. Ask for a shared revision with the same blob or review the changed content as a new result.

Only run these commands in a trusted Git repository. Verification establishes local availability and object identity. It does not authenticate the author, certify the file's claims, transfer files, update work items or change permissions.
