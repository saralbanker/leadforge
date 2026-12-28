# Owner-run first-touch email

## Start in the browser

On this computer, search the application menu for **LeadForge** or run `leadforge` in any terminal. You can also launch the recovery checkout directly from any directory.

```bash
bash "/mnt/data/projects/leadforge/leadforge/Open LeadForge.sh"
```

Keep the terminal open. If the browser does not open automatically, copy the full private link from the terminal into a browser on this computer. Keep the link private because it grants owner access. Press Ctrl+C in the terminal to quit after the batch finishes.

The standard dashboard and development server can preview drafts but do not expose the owner submission API. Open **Email Studio → First-touch outreach** to read the template or choose a prospect and preview the personalized greeting before reviewing a batch.

1. If the launcher already shows your SpaceMail account and uses `SPACEMAIL_PASSWORD` in `.env`, keep the existing profile. Updating the password in the window replaces the file reference with a separate saved password. For a new account, choose **Set up sender**. Save your provider's SMTP hostname, port, sender, login email, password and daily email limit. This stores a private local profile, without testing credentials or sending a message. Check the host and account carefully. Those identities stay fixed. Reopen Sender account to update the password or port.
2. In **Outreach**, use **Edit daily limit** in **Batch summary** to change the daily email limit. SpaceMail preselects unsent drafts up to the remaining limit. Other accounts start with up to **5**. Use **Select up to limit** or tick individual businesses. The eye icon previews the first-touch template, which uses a matching contact’s first name when available. After setup, the list excludes the historical contacts below. Record the provider approval reference if needed.
3. Choose **Review emails**. Inspect the frozen messages with the arrows or numbered buttons. SpaceMail shows the final check on the same page. For other accounts, choose **Continue to send**.
4. Check for previous sends, replies and opt-outs. Add optional notes. Confirm the selected emails once, then choose **Send**. After a pause, review a fresh batch. When the sender and SMTP login are the same Gmail address, Gmail authenticates at send time. Other senders require a recipient diagnostic review before release. An authentication rejection pauses sending and requires a fresh review. Keep the launcher open. **Stop sending** invalidates the launch. **Send history** shows the latest attempts.

Use one launcher at a time. A page refresh during delivery reconnects to progress. Before delivery, refresh discards your current selection. If the process exits during a run, check send history before preparing another batch. The old sender and rehearsal timer remain isolated.

The launcher uses the recovery workspace paths shown below. To use different files, set `LEADFORGE_WORKSPACE_DB`, `LEADFORGE_EXCLUSIONS_DB` and `LEADFORGE_OWNER_DIR` before starting it. The last directory defaults to `~/.local/share/leadforge/spacemail`. The separate CLI below shares that owner database. Skip its initialization if you already saved your sender in the browser.

## Decide which contacts the provider allows

[Gmail’s program policies](https://support.google.com/mail/answer/16734397) prohibit unsolicited commercial email. [SpaceMail’s acceptable use policy](https://www.spaceship.com/legal/hosting-aup/) requires confirmed opt-in for mailings. For SpaceMail and Gmail, the owner window lets you confirm existing permission once for the exact selected emails during the final check. This is recorded only for that batch. It leaves prospect records and future batches unchanged. The CLI still expects individual evidence or self-test eligibility. For cold business outreach, use an SMTP account whose terms allow the specific campaign and audience. Record the applicable terms or approval in `--provider-basis`. The software records your assessment and cannot verify it. Leave the option out for permission-based sending. A published address alone does not document permission.

The owner workflow imports known exclusions and relies on your manual review of prior outreach, replies, opt-outs, bounces and unresolved history. It never polls your inbox. The existing database's STOP and open investigations, including CMP-34, stay unchanged. All historical frozen business/address pairs are excluded even if their send outcome is unknown. If historical coverage is unclear, exclude potentially affected contacts before authorizing. Use one owner database for all batches so prior attempts and daily usage remain available.

## Optional command-line setup

Run from the engine Git root. The paths below match the recovery workspace. Set the three example values to the approved sender, SMTP login address and provider hostname. Keep the directory private.

```bash
umask 077
state="${LEADFORGE_OWNER_DIR:-$HOME/.local/share/leadforge/spacemail}"
mkdir -p "$state"
sender='sender@your-domain.example'
login='account@your-domain.example'
host='smtp.your-provider.example'
owner_mail() {
  ../.venv/bin/python -m leadforge.operational.phase2 --db "$state/owner.db" "$@"
}
owner_mail init-owner \
  --draft-db /mnt/data/leadforge_data/live_portfolio/workspace.db \
  --exclusions-from /mnt/data/leadforge_data/candidates/sqlite_phase1_0ef8e35/operational_candidate.db \
  --sender "$sender" --login "$login" --smtp-host "$host" --daily-cap 20
owner_mail status
```

The new database starts stopped. The workspace and stopped source are read-only. Exclusions are a one-time snapshot. Add subsequent suppressions and prior contacts in the owner database. In a new terminal, set `state` and define `owner_mail` again. Keep the database at its original path.

Store the account-specific SMTP secret in a private file named `$state/smtp.secret` with mode 0600. Use the provider's password for SMTP AUTH PLAIN over verified TLS. Never put the secret in the command, review notes or profile. For a private KEY=VALUE file, set `secret_file` to its absolute path and add `secret_env_key` naming the key. Create the profile once.

```bash
cat > "$state/smtp.json" <<PROFILE
{
  "account": "$sender",
  "login": "$login",
  "hostname": "$host",
  "port": 465,
  "tls": "implicit",
  "auth": "password",
  "secret_file": "$state/smtp.secret",
  "deadlines": {"connect": 10, "command": 20, "total": 90}
}
PROFILE
```

The other supported port and TLS combination is 587 with `starttls`. For permission-based Gmail submission use `smtp.gmail.com` with `app_password` or `xoauth2` and the corresponding private credential. The CLI does not refresh tokens. A profile must match the host, sender and login used at setup.

## Verify before release

Keep business sending stopped. Use a single consenting diagnostic recipient outside the prospect list. Check the original in the receiving mailbox, including placement, the receiving server’s own Authentication-Results and Return-Path. Check the reply arrives through the registered reply address. Wait for inbox monitoring to record the matching reply and Sent copy. Do not use a Sent copy or forwarded reply as the recipient export.

For SpaceMail, select **Verify SpaceMail sender** in Outreach or **Verify sender to send** at the final check. The window shows the latest SpaceMail diagnostic and whether the monitor has recorded its Sent copy and reply. For a SpaceMail diagnostic without a Sent copy, LeadForge can match the original authenticated submission trace to the exact queue ID, recipient and time in the local SMTP records. This still requires a monitored reply and all three receiver checks. The review records which evidence was used and leaves the Sent flag unchanged. Download the original `.eml` from the receiving inbox, enter the receiving server from its Authentication-Results header and confirm the source. LeadForge checks the file locally and records the review. Verification persists across days and restarts until an authentication rejection requires a new review. It invalidates the old preview. Review your selected recipients again and confirm before sending.

The following local import records the owner’s assessment. It checks the named receiver, a matching diagnostic and exact-domain DKIM plus SPF and DMARC passes. It accepts a direct message with a single Authentication-Results header. The owner must check that the file came from that receiver. The importer cannot establish a file’s origin or independently validate the DKIM signature. Use the receiver’s actual authserv-id.

```bash
owner_mail review-owner-auth --recipient-eml "$original" --receiver "$authserv_id" \
  --decision "$review_reference"
```

Only with explicit owner approval to change the visible identity, add `--use-gmail-from` for a diagnostic sent with the registered Gmail login as From. The registered domain address stays Reply-To. This retains all attempts, caps and suppressions. Recording evidence leaves STOP in place. Neither sending a diagnostic nor reviewing it establishes prospect permission.

A sender authentication rejection invalidates the launch. Keep the original suppressions. Never retry a failed batch. In the owner view, eligible counts exclude drafts awaiting permission or provider review. Contact qualification requires current official publication and domain MX evidence within 30 days. An MX record says nothing about whether a particular mailbox exists.

## Preview, approve and run

Use a weekday before 17:00 IST. Allow at least 8 minutes for 5 messages, 18 minutes for 10 or 38 minutes for 20, plus connection time. Pick a unique output path. These commands prepare a private file and print all proposed recipients and copy for review.

```bash
owner_mail resume --decision 'Open owner review for today'
batch="$state/batch-$(date +%Y%m%d-%H%M%S).json"
basis='Replace with the actual provider terms or approval reference for this audience'
owner_mail prepare-owner --count 10 --output "$batch" --provider-basis "$basis"
```

The command selects the oldest distinct validated, approved and unsent drafts. It skips excluded contacts, previous replies, historical matches and earlier attempts. It reports a shortfall instead of silently sending a smaller batch. Use `--count 20` for 20. With Gmail, omit both occurrences of `--provider-basis` below and above.

Review each message, sender, address, offer, opt-out wording and remaining project capacity. Check actual contact history including any manual sends. If a contact must be excluded, record it and prepare a new file. Replace the values below with the printed `reviewed_sha256`, `revision` and your actual review record. A changed revision invalidates the approval input.

```bash
digest='REVIEWED_SHA256'
revision='REVISION'
owner_mail authorize-batch --batch "$batch" --digest "$digest" --revision "$revision" \
  --provider-basis "$basis" --history-review 'Reference to the completed contact history review' \
  --decision 'Approve these exact first touches for today'
```

The following command sends actual mail. Run it only after deciding to release the batch. Keep the terminal open. The runner waits for 10:00 IST and enforces at least two minutes between submissions. It exits after this batch and cannot pick up a different launch.

```bash
owner_mail run-batch --live --digest "$digest" --provider-config "$state/smtp.json"
```

## Check or stop

From a second terminal with the same function and state directory, use these commands as needed.

```bash
owner_mail status
owner_mail stop --decision 'Pause outreach'
owner_mail suppress --kind email --value 'optout@example.org' --classification UNSUBSCRIBE --evidence 'Reply reference'
owner_mail exclude-prior-contact --recipient 'prior@example.org' --business 'business-id' --evidence 'Prior contact reference'
```

STOP invalidates the launch. It cannot recall an already submitted message. After STOP, resume and prepare a fresh batch. After an ordinary interruption between accepted submissions, check status and rerun the same digest. Unresolved attempts, an ambiguous result or a rejection halt the batch. Check the provider's records before deciding what happened. This CLI has no automatic recovery for unresolved attempts. Never recreate the database to retry uncertain mail.

`accepted` means the SMTP server accepted the submission. Delivery, replies and bounces need separate checking. The owner ledger records attempts and results. The original workspace's manual queue can still show those drafts, so avoid sending the same contacts manually. Status exit codes for the runner are 0 for complete, 1 for a halted batch and 2 for invalid input or an operational error.
