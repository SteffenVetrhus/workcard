"""Stand-in for `codex exec --json` on an account that is over its usage limit (2026-11-26): it takes the prompt, prints the
four events Codex printed that day and exits 1 without touching a file."""
import sys

sys.stdin.read()
MESSAGE = ("You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again "
           "at Nov 29th, 2026 5:30 PM.")
sys.stdout.reconfigure(encoding="utf-8")
print('{"type":"thread.started","thread_id":"0199-fake"}')
print('{"type":"turn.started"}')
print('{"type":"error","message":"%s"}' % MESSAGE)
print('{"type":"turn.failed","error":{"message":"%s"}}' % MESSAGE)
sys.exit(1)
