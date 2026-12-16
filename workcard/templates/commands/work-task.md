---
description: Turn a description into one Workcard task card and file it
argument-hint: <description of the work>
---
Use the foreman skill to turn this into a single task card: $ARGUMENTS

Pick the size honestly. If it is S or M, write a concrete goal, at least one runnable acceptance
command, a narrow scope and a budget, validate it with foreman_validate_card, then file it with
foreman_create_task (it is filed as proposed). Show me the card; only after I approve, call
foreman_approve so workers can pick it up. If it is L or bigger, file it as such and offer to break
it down with /work-breakdown.
