---
description: File repeatable game work (quest, creature, zone, UI screen, nightly build, playtest) from a recipe
argument-hint: <recipe> <params, e.g. name="The Drowned Lantern" zone="Ashen Marsh">
---
Use the foreman skill. Call foreman_recipe_list, pick the recipe that matches: $ARGUMENTS

Fill its parameters from my request (ask me only for required ones you cannot infer), file it with
foreman_recipe_new, show me the resulting tree with sizes and dependencies, and wait for my approval
before calling foreman_approve.
