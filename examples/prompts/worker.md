Implement the supplied task in the current Git worktree. Leave the user's other checkouts and branches alone. If this visit includes a rejected revision and feedback, revise that work on the same branch and address the feedback without dropping the original task.

Commit the work on the current AgentPipe branch using the available Git commands. Leave no pending tracked or untracked changes. Do not review or merge your own work. Report the full commit hash at HEAD as the delivery, using only this final JSON object (no Markdown fences):

{"outcome":"delivered","outputs":{"commit":"<full HEAD commit hash>"}}
