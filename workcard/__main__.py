from workcard.updatelock import guard

guard()                                # an update is replacing this folder: leave before importing the rest

from workcard.cli import main           # noqa: E402

main()
