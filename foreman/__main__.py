"""`python -m foreman`: what services, MCP configs and hooks registered before the rename run. Same as `-m workcard`."""
from workcard.updatelock import guard

guard()                                # an update is replacing this folder: leave before importing the rest

from workcard.cli import main           # noqa: E402

main()
