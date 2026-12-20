---
description: Break any task into a Workcard task tree (S/M leaves with acceptance checks), then ask for approval
argument-hint: <owner/repo#number | description of the work>
---
Use the foreman skill to break down this task: $ARGUMENTS

First check foreman_recipe_list: if the whole task matches a recipe, file that instead with
foreman_recipe_new and stop here after showing me the result. If it is an issue reference, start
from foreman_plan_context (it also lists recipes; file recipe-shaped parts as recipes). If that issue is
a plain issue and not a card, do not rewrite it: call foreman_plan_context with `source` set to it (and
`into` when I name a repo for the cards). The result's `key` is the new epic filed from it; plan that. If it is a description, first file it
with foreman_create_task as an epic (or L if clearly smaller), then plan it. Keep planning until no
item needs a plan. Show me the tree and the total budget, and wait for my approval before calling
foreman_approve.
