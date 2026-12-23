Every action carries the same fields; fill the ones that apply and leave the rest null or an empty list.

- `type`: "new_task", "update_task", "done_task", "cancel_task" or "reopen_task".
- `task_id`: the id from the task list ("T4"). Required for everything except new_task.
- `name`: for a new task, a short name someone would recognise next week: verb, thing, for whom ("Cetak 200 undangan untuk Bu Yanti"). In an update, only when the work itself was renamed; a new date, owner or item is not a new name.
- `owner`: the member's name exactly as in the people list, or null when nobody owns it. In an update, null means unchanged; write "none" to remove the owner.
- `deadline`: "YYYY-MM-DD" or null. In an update, null means unchanged; write "none" to remove the date.
- `deadline_time`: "HH:MM" or null.
- `items`: for new_task, the list lines as {name, qty, unit}, for things with a stated quantity. Leave it empty when the task is about one thing with no quantity said.
- `add_items`, `remove_items`: for update_task. remove_items holds item names.
- `note`: for update_task, a short note worth keeping (a blocker, partial progress, a reason). Null for a plain change of date, owner or items.
- `certainty`: "sure" or "maybe" for new_task. In an update, "sure" confirms a task that was saved as maybe.
- `source_message_ids`: for new_task, the ids of the messages the task comes from (the bubble with the list, the bubble with the promise), so they are marked as handled.
