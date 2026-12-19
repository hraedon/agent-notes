# Can I use this review?

The request receipt tells you a job entered the queue. To find out how it ended, look it up and check which version of your work the reviewer saw. The steps here only read information. Applying a review or sharing a file is a separate choice.

| What do you have? | Where to start |
|---|---|
| An original request for a standalone brief | Look up that exact request. Compare the queued title and brief with your own instructions, including any shortening warnings. |
| An original request about a work item | Look it up, [compare the requirements at dispatch](#did-the-worker-see-the-same-requirements) and check for later edits. A new reader cannot recreate a missing worker comparison. |
| A timeout, partial output or lost receipt | [Recover the number](#if-the-sender-exited-or-the-wait-timed-out). Keep the error and any warnings. Do not submit again. |

## Look up the submitted version

Use the original project checkout and workspace with your own authorized session. Your **reader** is the copy of agent-notes doing the lookup. [Verify its installed build](#changing-installed-clients) against a trusted release or source before running it. The version number alone can be misleading. Substitute the full path to that copy in PowerShell. This first check uses local help only.

```powershell
$reader = 'C:\Approved\agent-notes.exe'
if (-not (Test-Path -LiteralPath $reader -PathType Leaf)) { throw 'Hold. Check the approved reader path.' }
$helpText = & $reader review show --help | Out-String
if ($LASTEXITCODE -ne 0 -or $helpText -notmatch '--expect-base' -or
    $helpText -notmatch '--expect-head' -or $helpText -notmatch 'dispatch_text_sha256') {
    throw 'Hold. This reader cannot confirm the reviewed revisions and work item text.'
}
```

Check the original private submission from `review request --json` against the work you meant to send, including the project, workspace, worker and instructions. Use its `request_id`, `base.sha` (the merge base) and `head.sha` (the reviewed commit). Do not substitute the current base branch tip or take these numbers from a reply. Without a trustworthy record, hold the decision.

Run this next block in the same PowerShell session. Replace the example path with that original UTF-8 JSON file. This example stops on local changes so you can inspect them. Keep your files. You can still investigate an older review in a separate, clean checkout at the intended commit.

```powershell
$submission = Get-Content -LiteralPath 'C:\Private\submission.json' -Raw -Encoding UTF8 -ErrorAction Stop |
    ConvertFrom-Json -ErrorAction Stop
$number = $submission.request_id
$base = $submission.base.sha
$head = $submission.head.sha
if ("$number" -notmatch '^[1-9][0-9]*$' -or "$base" -cnotmatch '^(?:[0-9a-f]{40}|[0-9a-f]{64})$' -or
    "$head" -cnotmatch '^(?:[0-9a-f]{40}|[0-9a-f]{64})$' -or $base.Length -ne $head.Length) { throw 'Hold. Check the original request number and both full commits.' }
$here = git rev-parse --verify HEAD
if ($LASTEXITCODE -ne 0 -or $here -cne $head) { throw 'Hold. This checkout is on a different commit.' }
$changes = git --no-optional-locks status --porcelain=v1 --untracked-files=normal
if ($LASTEXITCODE -ne 0 -or $changes) { throw 'Hold. Check local changes before relying on the review.' }
$shown = & $reader review show $number --expect-base $base --expect-head $head --json
if ($LASTEXITCODE -ne 0 -or -not $shown) { throw 'Hold. Check the lookup error, workspace, request number and commits.' }
$shown
```

Read the private result. Check the project, request, both commits, worker, model and subject again. Exit zero only means the lookup worked. A green review still needs a separate decision by someone allowed to approve it. Before approving, explain which work would advance, why review is required and what would happen if it waits. Neither a lookup nor a reviewer’s message merges code.

## Did someone else review this commit?

Keep every known request number. After verifying the original above, use
`& $reader review list --related-to $number` if the verified reader lists that
option in `review list --help`. Keep the output private. It searches across
sessions in this workspace for the same project and full reviewed commit,
then shows the newest 20 matches by default. The original counts toward
the limit. A different base changes the comparison. Even identical commits
can have different instructions.

**Hold if the lookup fails, the page is full or the original is missing.**
With `--json`, check the exit code, the length of `requests` against the limit
and the original `request_id` against the receipt. Increase `--limit` for a
full page or ask for saved numbers. Older readers can use a wider workspace
list in private JSON without `--mine`. Compare the project and full head.
The ordinary text display shortens commit IDs. A search can miss removed
requests or work on another commit or in another workspace. Older originals
missing reviewer or workspace details cannot anchor this filtered search.

For example, after the private check above, this optional PowerShell block
shows only numbers and starting commits. It passes the limit explicitly.
Keep the verified original even if this check fails. Keep an unknown base
as a lead by number. Confirm the starting commit from a separate receipt
before trusting a comparison.

```powershell
$limit = 20
$rawList = & $reader review list --related-to $number --limit $limit --json
if ($LASTEXITCODE -ne 0) { throw 'Hold. Check the reader, stored request and workspace.' }
$matchesPage = ($rawList | Out-String | ConvertFrom-Json -ErrorAction Stop).requests
if ($matchesPage -isnot [array] -or $matchesPage.Count -ge $limit) {
    throw 'Hold. Check the list format or increase the limit. Older requests may be missing.'
}
$original = @($matchesPage | Where-Object { $_.request_id -eq $number })
if ($original.Count -ne 1 -or $original[0].base -cne $base -or $original[0].head -cne $head -or
    $original[0].project -cne $submission.request.payload.project) {
    throw 'Hold. The list did not confirm the original. Check the receipt and workspace.'
}
$matchesPage | ForEach-Object {
    $start = $_.base
    if ($start -isnot [string] -or $start.Length -ne $head.Length -or $start -cnotmatch '\A[0-9a-f]+\z') {
        $start = '[unknown base]'
    }
    [pscustomobject]@{ request_id = $_.request_id; base = $start }
}
```

Check each lead separately with `review show`, its own revisions, instructions
and findings. Resolve conflicting evidence before proceeding. A list cannot
establish agreement. A recommendation is advice only.

## Read the result

| Observation | Meaning and next step |
|---|---|
| Request stopped on local Windows with REVIEW_PLATFORM_UNSUPPORTED before enqueue | Nothing was sent. Use an already approved Linux or Mac worker with `--on WORKER`. Explicit choice takes precedence over AGENT_NOTES_REVIEW_VM. |
| A reply reports REVIEW_PLATFORM_UNSUPPORTED | The request was sent. The worker rejected it. Confirm the original job ended and choose a supported worker approved for the project. |
| Timeout | The request was sent. Keep its number and repeat only the lookup with `review show`. The job might still finish. `retryable` is false because repeating `review request` can start a second paid review. |
| queued, claimed or replied | These describe message delivery. A reply can contain an error. |
| expired without a reply | Stop waiting. Keep the original receipt and check the [worker's history](#did-anyone-pick-up-an-expired-request). Do not automatically resend, approve or clean up files. |
| request missing | Confirm the number and original workspace. An old request can be removed even while a reply or saved result remains. Hold the decision. |
| execution failed | Check the error code. For `JOB_INTERRUPTED` or `REVIEW_ATTEMPT_CONFLICT`, [keep the original receipt and pause](#if-the-worker-replied-without-a-result-or-an-attempt-conflicts). |
| execution conflict | Hold the result. Inspect the target, attempts and competing messages. More than eight replies also require manual inspection. |
| evidence unchecked | Use show for a journal check. Older replies may display historical findings when the project, subject, revisions and stored file still agree. Treat these as reading material only. A missing or refiled subject can prevent display. |
| evidence missing, unavailable or mismatch | Hold the result. Check the store, subject, commit and artifact. |
| evidence matched | Read the verdict and recommendation. A store_only recommendation records findings only. Any transition is a separate command with its own eligibility and independence checks. A change request still needs attention. |

**For a standalone review**, keep your original brief privately. The sender
keeps at most 200 title characters and 16 KiB of UTF-8 brief text. A warning
on the receipt means the reviewer got a shortened copy. Compare both fields
in `request.payload` with your intended instructions before using a result.
A match covers only what was queued. Check both fields even if an older
sender gave no warning. A generated brief lists up to 50 commit subjects.
The shorter inbox subject is a label. Check the actual title and brief in
`request.payload`. A request linked to a work item uses a separate
comparison of the full text, described below.

With `--brief -`, send UTF-8 through the pipe. A normal Windows pipe can
otherwise change a comparison sign such as ≥ before a review even starts.
This sender reads redirected input as UTF-8 by default. If your source
uses another encoding, set `PYTHONIOENCODING` for this invocation to match
it. Unreadable input stops the request before it enters the queue, even
with a replacement error handler. An empty pipe, only whitespace or a NUL
also stops the request. If the commit summary is what you want, omit
`--brief`. Literal arguments and the console encoding are unchanged. Check the text at the source too. A shell may already have
changed a character or added a final newline. Input uses normal text-mode
line endings, so CRLF and lone CR become LF.

## Did anyone pick up an expired request?

A timeout ends the command's wait.
A request normally expires seven days after submission. The dispatcher skips
expired requests even when a worker claimed one before it expired. A worker
can still be active or have stored a result. While both records remain, a
reply takes precedence in the lookup. Both show and list use the database
clock to check expiry. After removal a request lookup cannot establish
whether a review ran.

In `review show NUMBER --json`, look at `request.claimed_by` when
`outcome.delivery` says `expired`. Execution remains unknown.

- **No claim recorded** (null). Check the worker name, whether it is
  reachable and whether it is approved to handle this project. Before
  considering a fresh request confirm there is no running or saved review.
- **A claim is recorded.** Ask the operator to inspect the active process
  and [attempt journal](#if-the-worker-replied-without-a-result-or-an-attempt-conflicts)
  privately. An unfinished job can outlive delivery. If no result can be
  verified, keep this one on hold and use the project's normal independent
  review process for a new decision.

A fresh request needs the normal authority for that project and may cost
extra. Old readers can report `claimed` past expiry. Check with the worker
operator if you are unsure which reader you have.

## What was reviewed?

When you receive a review, use the request number, project and both commit IDs together. A newer dispatcher also stores the request number inside the review itself. A work-item review from an older worker may match both commits yet lack that number. You can read its findings, but you cannot establish which request produced them. Briefs already carry the request number in the subject. A disagreement about the work item, model, target or stored result is a reason to pause. Keep both receipts when reporting a disagreement.

### Did the worker see the same requirements?

A work item can change while a request waits. The worker reads it again before sending it to the reviewer. A match with the journal establishes which review came back. Check the requirements separately. The text view of `review show` reports this comparison on matching work-item reviews. This view still displays the findings when the comparison is missing or fails. It withholds the verdict line in those cases. The command only looks up records.

Look for `dispatch_text_sha256` in `review show --help` on the reader. Older readers can print a verdict without a text comparison. Use a reader with the check and retain the original submission. When the check is missing, examine the item history before acting.

- If the texts match, check for later edits before using the review.
- If they differ, hold the result for the original request. A newer sender and worker can compare the complete text even if only a shortened copy appears in the request. An older sender may have lost part of it. Check the full work item at review time against what you intended before deciding whether a new review is necessary.
- If the worker omitted this check, compare the original and historical requirements by hand. There is no evidence of agreement in the missing field.

A newer worker adds `artifact.dispatch_text_sha256` only to message-backed work-item reviews. The worker hashes the full title prefixed with the identifier and a colon and space, and the full body before JSON quoting for the prompt. The worker's calculation preserves Unicode, whitespace and line endings before any sender-side display limits. The digest is an assertion by the worker. This adds no second copy of the text. Treat the digest as private too. It can disclose matches to guessed requirements.

For scripts, compare the response from **show** against the agreed scope.

- Require `outcome.version == 1`. Match `outcome.request_id`, `outcome.target`, `outcome.base_sha` and `outcome.head_sha`.
- Check `request.payload.project` and `request.payload.work_item` or `request.payload.brief`. A worker reads the live work item's title and body at dispatch. Check for changes in scope.
- Check `attempt.model_identity` and `attempt.reported_model_identity`. A null `request.payload.model` lets the worker choose its default. Hold a result if required information is missing or unexpected.
- Require `outcome.execution == "succeeded"`, `outcome.evidence == "matched"` and an explicit `outcome.verdict`.

After these checks, compare against the **original private submission**. A newer sender checks that the body belongs to the item it just read. If that fails, nothing is queued. The visible request trims the combined title and keeps at most 200 characters. Bodies above 16 KiB have a shortened copy. When either field changes for display, the sender saves the full pair's digest in `request.payload.submitted_text_sha256`. The newer worker independently computes a second digest, `artifact.dispatch_preview_sha256`, only when the same display rules affect its fields.

The example assumes `submission` and `shown` are the decoded JSON documents for the same **work-item** request. A standalone brief has separate subject checks and uses none of these fields. Keep both documents private. Incomplete evidence calls for inspection.

```python
import hashlib
import json
import re

original = submission["request"]["payload"]
returned = shown["request"]["payload"]
artifact = shown["artifact"]
for key in ("title", "brief", "submitted_text_sha256"):
    if (key in original) != (key in returned) or original.get(key) != returned.get(key):
        raise ValueError("The returned request differs from the submission")
pair = {"title": original["title"], "brief": original["brief"]}
if not all(isinstance(value, str) for value in pair.values()):
    raise ValueError("Missing title or body")
data = json.dumps(pair, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
visible = hashlib.sha256(data).hexdigest()
expected = visible
if "submitted_text_sha256" in original:
    expected = original["submitted_text_sha256"]
    if (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or expected == visible or artifact.get("dispatch_preview_sha256") != visible):
        raise ValueError("Check the full and displayed requirements")
elif "dispatch_preview_sha256" in artifact:
    raise ValueError("A shortened copy needs evidence from both ends")
if artifact.get("dispatch_text_sha256") != expected:
    raise ValueError("Check the original and historical requirements before relying on this review")
```

An older sender may have shortened the text without preserving a digest. If sender support is unknown, the visible request alone cannot establish the original intent. Check the history. A match today also cannot rule out an edit after dispatch.

Checking the exit code, reading the message or taking an older verdict from the raw artifact can mistake a successful lookup for agreement. A matched result can still request changes.

The JSON field `outcome` version 1 appears on request, show and individual list entries. Older fields including status remain available. A successful command reports a successful lookup or delivery. Only show returns a verified verdict, after comparison with the journal. Existing work-item transitions enforce their own rules. A message body is peer content and cannot grant permission. The normal text views leave out that raw message. The JSON reply and the original mailbox delivery still contain it. In particular, an older worker may suggest a command that would change a work item before the evidence has been checked.

## If the sender exited or the wait timed out

Keep the error and any warnings, including warnings about shortened text.
A timeout ends the wait. The request may already be running. Do not submit
again. An error gives you a way to investigate, never a replacement for
the original submission or permission to approve work.

If a wait timed out, look for the request number in the error detail.
In JSON output, decode the JSON string at `error.detail` to read `request_id`.
If you lost the number, use the [verified reader](#look-up-the-submitted-version)
and run `& $reader review list --json` from the original workspace. The default limit is 20. Increase `--limit` as needed.
Omit `--mine` because it filters by the current session. Check each plausible
request with `review show` and both independently known revisions. Several requests may
share a head. If the subject or worker is unclear, hold the result.

## If the worker replied without a result or an attempt conflicts

Keep the original receipt and request ID. Neither notice gives you a verified
verdict. Do not resend the request, approve the work or clean up files.

- `JOB_INTERRUPTED` is a reply without a verified decision. The review may
  still be running, the worker may have saved a result already, or the review
  may have stopped partway through. No second reply will follow.
- `REVIEW_ATTEMPT_CONFLICT` means the worker found a conflict in its records.
  Keep both receipts. Use `agent-notes review show` with the **earlier** request
  number to see whether that request completed normally. If it too reports
  an interruption, the requester cannot recover a verdict by asking again.
  A new number cannot replace the earlier attempt or connect its result to
  the new request.

In JSON, `outcome.delivery` can be `replied` and `outcome.execution` can be
`failed` together. On such a failure, `review show` leaves `attempt` and
`artifact` null because it skips that lookup. Neither null establishes
absence. The text of `instruction` in a waited receipt reflects the reply.
Use the structured outcome to guide software. Treat the reply body and
error detail as unverified messages.

Ask the person who runs the review worker to check three things privately.
Is the review process still running? Does the attempt journal, the worker's
record of each review, show a saved result? Is the temporary checkout, the
copy of the code used for the review, still there? Keep the records and code
private. A saved result alone cannot authorize approval. This is operator
guidance. A separate eligibility check may consider a stored attempt without
checking message delivery. If the original review cannot be verified, leave
it on hold. Ask an authorized independent reviewer to assess the work under
the usual rules if a decision is needed. Do not edit the item or change
models just to get past the conflict.

A new review may cost extra. An attempt uses the item identity, head commit,
requested model and a digest of the review prompt as its key. A fresh
request number does not change this key. Requests without a work item,
including a default brief, get a new identity on every submission. Repeating
one can start another paid review.

## Would accepting this change the work item?

Reading a verdict leaves the item where it is. A review can recommend
`store_only` even when its verdict is `accept`. Treat this as advice. The
recommendation itself neither authorizes nor prevents a later transition.

Only consider a separate decision if you have authority for that item.
It changes the shared record for everyone. Passing adversarial review moves
an item from `in_review` to `in_human_review`. Accepting it there marks it
`done`. Each requires a written reason (`--note`) and its own eligibility
and independence checks. A delegated attempt can be consumed by a successful
transition. Neither action merges code. If you decline or wait, this review
leaves the status unchanged and its findings available. Look up the current
state first because someone else may already have acted.

A stored attempt marked `transition_pending` or `transition_applied`
can already be in use or consumed. Inspect the current item and journal
before considering another decision.

## Changing installed clients

Readers and dispatchers can run different code. Check the installed build
against the intended release artifact or source revision. Confirm that
`agent-notes review show --help` includes both expected commit options
and that `agent-notes evidence verify --help` works. Versions and command
names alone cannot prove which reader you installed. Installing a different
build with the same version may succeed while leaving the previous files
in place.

If authorized to update clients, retain the trusted prior build for
rollback. Change readers first so they hold unverifiable older results.
Test a known review before updating workers separately. Returning to an
older reader removes those checks. Preserve the evidence and keep decisions
on hold until verified with a suitable reader. Neither upgrading nor
rolling back a client rewrites old attempts.

## Share one file with another checkout

Use a trusted checkout and a local baseline that represents shared history. This PowerShell example uses the agent-notes repository. Use the [verified reader](#look-up-the-submitted-version) in the same PowerShell session and substitute your project slug, shared baseline, revision and file. Both readers must agree on the project and file.

    $ref = & $reader evidence create --project agent-notes --baseline refs/remotes/origin/main --rev refs/remotes/origin/main --file README.md --json
    if ($LASTEXITCODE -ne 0) { throw "Hold the handoff and inspect the reference." }
    $ref | & $reader evidence verify --project agent-notes --baseline refs/remotes/origin/main --json
    if ($LASTEXITCODE -ne 0) { throw "Keep the original record and check the shared history." }

Keep the original `$ref` for the handoff. The output of verification describes a check. Sending the record or adding it to a work item is a separate action.

The baseline accepts HEAD, a full commit ID or a fully qualified ref. Use the remote-tracking ref in both checkouts for shared work. A local commit ahead of that baseline fails the check. An ambiguous origin/main shorthand is refused.

The receiver must repeat verification in its own checkout with its own trusted baseline. Omit `--project` only when the checkout folder name matches the agreed project slug. The explicit slug is an operator assertion. No project database or network lookup establishes repository ownership. A stale tracking branch or shallow clone can leave a genuine reference unverified.

Verification accepts one UTF-8 JSON object up to 8192 bytes. It checks a commit, ancestry, a literal repository-relative regular file and the local blob ID. It ignores working edits and does not execute file contents. A nonzero exit holds the handoff. The JSON error detail contains the reason. Preserve the original reference. Ask for a shared revision with the same blob or review the changed content as a new result.

Only run these commands in a trusted Git repository. Verification establishes local availability and object identity. It does not authenticate the author, certify the file's claims, transfer files, update work items or change permissions.
