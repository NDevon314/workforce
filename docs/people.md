# Running your businesses in Workforce

**Start in All businesses.** Check **Needs you** for decisions, then **Stuck** for work that cannot move. Open a business before sending instructions. Check its name again before approving anything.

[First setup](#first-setup) · [Daily check](#daily-check) · [Giving work](#giving-work) · [Staff](#checking-on-a-person) · [Costs](#managing-usage) · [Recovery](#when-work-stops) · [Backups](#protecting-your-work)

## Daily check

| What you want to know | Where to look | What to do |
| --- | --- | --- |
| Who needs a decision? | All businesses → Needs you | Open a count to read the questions. |
| What cannot move? | Stuck → See what’s stuck | Read the reason on the blocked staff list. |
| Who is working now? | The working count on a business | Open the filtered staff list. Go back to return to your previous view. |
| What changed since yesterday? | Updates → Brief me now | Compare the summary with Tasks and the actual results in Outputs. |
| Which business is using the most tokens? | All businesses → Tokens today | Open the business and check its workload and model choices. |

**Example.** A business has three questions and nobody working. Open the questions first. If the team needs a plan approved, read the scope and answer that question. Return to Tasks and look for the next step to start. If nothing moves, check for a pause or a usage limit before sending the request again.

To pause one business, open its name and choose **Pause**, or use the header button. **Quit** saves and closes Workforce. Staff continue when you reopen it.

**Pause all affects hidden businesses too.** The same applies to **Ultra off for all**. Resume all brings back businesses paused as a group. Check individually paused businesses separately.

**Ask the manager** can summarize eligible businesses together. It sees summary information and excludes local-only businesses. It cannot inspect files or private team conversations. A manual question uses cloud tokens even with automatic reviews off. A suggested action needs a separate click. With automatic reviews enabled, the manager can independently stop an unstarted, word-for-word duplicate task or turn off manually enabled Ultra when the plan runs low. Clearing the chat leaves pending suggestions in place.

## First setup

1. Follow [Installation](installing.md). On Windows, run **Start Workforce**. On Mac, use **Start Workforce.command**. On Linux, run `./scripts/install.sh` and then `./scripts/run.sh`.
2. Connect one way to run the team in Welcome. You can start with Claude, ChatGPT or a local model. You can change this later in **Settings**.
3. In Welcome, enter **Business name** and **What should your team do?** Give the team one small request and select **Start**. For another business, use the name at the top left → **+ New business**. Leave **Skip the options, just start** unchecked to review the choices before selecting **Create**.
4. Start in **Simple**. Switch to **Advanced** in Settings when you need more controls. On a phone, look under **More** for pages outside the main navigation.

Already have project material? Open the intended business first. In Advanced, go to **More → Import**. Preview a Nimbalyst share link, continue a Claude Code session as a task or upload a Claude.ai export. [Import options](importing.md)

## Answering questions

Open **Inbox → Open**. Check the business, requester and proposed action. Use **Show details → Explain this** if the consequences are unclear.

- **Ask** keeps the question open while you get more information.
- **Answer** resolves the question. Search **Answered** later to check what you agreed to.
- If **Skip this question** appears, read the effect first. Skipping can reject an action, return a plan for revision or let work start with recommended choices. Some decisions, including budget questions, need an explicit answer.

After a bulk review, check Open again. Items left out of the review may still need a decision.

## Giving work

On desktop, find **What should your team do?** on the right. On a phone, open **Updates**. Send the request to the Chief of Staff for coordination. Choose a specific person for a narrow assignment. Use **Messages** for a conversation with that person.

> Compare two options using the material already in this business. Put the trade-offs and your recommendation in one document. Stop before buying, publishing or contacting anyone.

Tick **Ask for my approval before starting** when you want to review the plan. Research may still happen. State any limits on research explicitly. Check **Tasks** for the assignment and **Outputs** for the result. Use **Outputs** for images and **Documents** or **Files** for other work.

For recurring work, check **Routines** before creating another schedule. Review the recipient and permissions before enabling email or webhooks. These can affect real people and systems.

## Checking on a person

In **All businesses**, choose **Staff** on the business row, select a person and choose **Open staff profile**. In Advanced, you can also open a card in **Org chart**. Compare their task with recent activity and messages. In Advanced, use **Org chart** to see who manages them. Use **Audit** to investigate a particular action.

- **Busy** covers the last ten minutes and can include blocked time. Check the task before assuming progress.
- **Success** compares completed tasks with completed plus failed tasks. Look at the failure reason before evaluating a person.
- **Context** shows how full the current working window is. **Tokens used** tracks usage since hire.

Keep stable facts in **Shared facts**, repeatable lessons in **Playbook**, and measurable targets in **Goals**. Use **Tables** for structured records, **Evaluations** for repeatable checks and **Guardrails** for limits. See [Features](features.md) for individual controls.

## Managing usage

**Auto** lets Workforce choose a mix. **Local** keeps model calls local. **Cloud** can use GPT or Claude as the primary model. ChatGPT connects through signed-in Codex. Optional GPT cover can keep work moving during Claude subscription limits. Check the active provider and the work completed before asking for a retry.

A daily business budget and an account-wide plan limit measure different things. Check both. **Ultra** can increase consumption. Use **Automatic** to let it rest and resume, or turn Ultra off to conserve usage. [How tokens and memory work](brains-and-tokens.md)

## When work stops

1. Check the business name, pause status, open questions and blocked task reason.
2. Check budget, provider access and tool permissions. For slow image jobs, inspect the queue. ComfyUI and Ollama may share the GPU. [GPU and images](gpu-and-images.md)
3. Check Outputs and Audit for partial results, especially before repeating an external action. If a worker has lost the thread, check their notes before using **Fresh context**. External agent programs manage their own context.
4. After a restart, reopen the task and confirm its latest result. Check saved drafts before retyping a long answer.

## Protecting your work

In **Settings → All settings → Backups**, choose a private folder, ideally on another drive. Save the folder, then select **Turn on backups**. By default, Workforce backs up changes daily and keeps seven copies. Keep separate copies of large or ignored files. History, secrets and private columns can be missing. Restore creates a new paused business with email off. Verify files and connections before resuming.

For phone access, open **Settings → All settings → Phone and remote access**, set a unique password, select **Turn on remote access** and restart. Use trusted private Wi-Fi or Tailscale HTTPS. Never forward the dashboard port to the internet. On iPhone, add the page to the Home Screen before using the bell → **Notify me**. [Phone setup](phone.md) · [Security settings](security.md)

## More help

[Getting started](getting-started.md) · [Dashboard](dashboard.md) · [How work moves through the team](how-it-works.md) · [Release history](../CHANGELOG.md) · [All documentation](README.md)
