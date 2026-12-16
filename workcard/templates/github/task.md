---
name: Workcard task
about: A quantified unit of work for an agent or a job runner
labels: ["fm:proposed"]
---
<!-- fm:task -->
```yaml
type: agent                # agent | job
goal: "One sentence outcome that a reviewer can verify"
acceptance:                # runnable commands that prove it is done
  - "pytest tests/test_example.py"
scope:
  paths: ["src/example/**"]
  forbid: []
budget: { minutes: 20, tool_calls: 40, tokens: 200k, files: 4 }
size: S                    # S | M run directly; L | epic must go through `work plan`
requires: { agent: any, caps: [] }
depends_on: []
parallel_safe: true
# job: { runner: blender, args: { file: scenes/intro.blend, frames: "1-24" } }
```

Context, links and constraints for the agent go here.
