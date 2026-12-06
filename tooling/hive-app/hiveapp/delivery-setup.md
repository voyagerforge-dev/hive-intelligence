### Get your Hive tasks every morning

Paste this prompt into a scheduled conversation. The run should list your work, then wait for you. Use the email digest if your platform or plan cannot run the Hive connector on a schedule.

> Check my Hive review tasks. Call the Hive connector's my_review_tasks. If nothing waits, say "Nothing waits for you in Hive" and stop. Otherwise call list_review_tasks, show the groups oldest first, and name the card you would open first. This is a scheduled check: do not open a card, do not decide, change, undo or record anything, and do not send or draft any message. Then wait for my answer.

#### Claude: Scheduled tasks

1. Connect Hive in Claude on the web or desktop. On Team or Enterprise, an Owner adds the connector first.
2. Open Scheduled in the left sidebar and create a task, or ask Claude to schedule one.
3. Paste the prompt. Choose weekdays at 08:30, or your own time.
4. Keep the Hive connector on for the task.
5. Set the approval mode to Manual. When Claude asks about my_review_tasks and list_review_tasks, choose “Allow for all scheduled runs”.
6. Never choose that option for get_review_card, decide, decide_batch, undo_decision, record_clarification or submit_audit.
7. Open the run's session and answer there to start the review. Scheduled tasks require a paid plan.

#### ChatGPT: Scheduled tasks or your dot

1. Connect the Hive app on ChatGPT web. On Business, Enterprise or Edu, an admin creates and publishes it first. Free, Go and Plus do not support this connector.
2. For a scheduled task, say “Every weekday at 08:30:” and paste the prompt. Manage it on the Scheduled page. Turn on push or email under Settings > Notifications.
3. For a dot, connect Hive under Customize > Plugins. Ask your dot: “Every weekday at 08:30:” and paste the prompt.
4. Set the dot's custom rule to “Never call Hive's decide, decide_batch, undo_decision, record_clarification or submit_audit unless I answer in this conversation.” Set Hive's actions to “Ask before taking action”.
5. Answer in the run's conversation to start the review. On ChatGPT Pro, you can see your tasks but must decide on another platform.
6. Scheduled tasks and dots with custom Hive connectors are not yet confirmed. Use the email digest until verified.

#### Grok: Automations or a Grok Bot routine

1. At grok.com/connectors, choose New Connector, then Custom. Enter the Hive address and sign in. On Business or Enterprise, a team admin provisions the connector first.
2. For an automation, open Automations and choose weekdays at 08:30. Paste the prompt and mention the connector with “@Hive”. Use “Run now” once to test it.
3. For a Grok Bot, connect the Hive MCP server by URL (Remote HTTPS, with the client ID and secret from Hive Settings). Make a routine on a schedule with the prompt. Keep Auto Review on.
4. Open the run's conversation and answer there to start the review.
5. Automations with custom Hive connectors are not yet confirmed. Use the email digest until verified.

#### Any other platform

1. If the platform can run a prompt on a schedule and call a remote MCP connector, use the same prompt.
2. Pre-approve only my_review_tasks and list_review_tasks.
