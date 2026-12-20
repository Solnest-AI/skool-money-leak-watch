# Money Leak Watch

**Solnest AI  |  AI Employees  |  Member edition 1.0**

Day 2 of each month at 09:00 local time.

## Start here

For a bank feed, your own Plaid developer access with Transactions enabled. A sandbox demo is included.

Open the installed Money Leak Watch folder in Claude Code. Ask it to read CLAUDE.md and set up this agent using your accounts. Start with the first check and leave recurring work off until you understand the result.

The installer puts the working copy in `~/solnest/ai-employees/money-leak-watch`. Your operating system account must remain logged in and the computer awake for the local schedule. Claude and third-party usage may incur costs. Check your plan and access before running anything on real data.

## Setup and controls

1. Run `python leak_watch.py --sample`. It uses fictional transactions. Review the prior-month comparisons, recurring vendors, increases and potential duplicates. This is a review report. It does not cancel subscriptions or move funds.
2. Run `python plaid_feed.py init` and open the resulting client.json in a local editor for the member. They fill in client_id and secret from their own [Plaid dashboard](https://dashboard.plaid.com/developers/keys). Start with environment sandbox. Set the appropriate country and a single currency. Keep local_user unchanged. Real connections require the member’s own production approval and product access. Some bank OAuth flows need a registered HTTPS redirect and a hosted return flow, which the local helper does not provide. Do not promise every bank will connect.
3. Run `python plaid_feed.py link`. The member completes Plaid Link in their browser. Use only one connection per institution and accounts in one currency. Never paste bank credentials or tokens into chat. Run `python plaid_feed.py sync`, then `python leak_watch.py --dry-run`. Verify the account, currency, date range, positive amounts for money out and the treatment of pending purchases. Initial transaction history can take time.
4. For live use, change the environment and keys together and repeat link and sync with production access. Keep sandbox data separate. A successful sync replaces the local Plaid report input. The tool refuses to combine the feed with other import files. The analysis needs several completed months of history. Never treat unavailable history as zero.
5. Run `python plaid_feed.py enable` to refresh the feed before each scheduled report. Confirm `python leak_watch.py --no-alert` generates a new local report. The member’s private data is under ~/.solnest/money-leak-watch. Copy settings.example.json to settings.json there only if missing. Use the same currency. Reports and tokens must never be shared. The optional file importer is separate and does not refresh a bank connection.
6. With permission run `python scripts/schedule.py install` and `python scripts/schedule.py status`. Use `python scripts/schedule.py remove` to stop and `python plaid_feed.py disable` to stop automatic feed refresh. To end bank access, disconnect through the provider too. If a sync fails, check the data date, bank consent and log before trusting an older report. Telegram summaries are optional and can include financial details. Keep alerts off for practice.

## Keep it working

Check the first real result against a source you know. Repeat one input and check for duplicates. Treat a failed sign-in or stale date as a failed run. Check logs and the last completed output after sleep, restart or an account change. A listed job alone proves only registration. No independent uptime monitor is included.

New releases are checked when Claude Code starts and a check is due. Keep your settings, authorizations, transcripts, transaction history and logs private. Never re-share the installed directory. A new member should use the link in Skool.
