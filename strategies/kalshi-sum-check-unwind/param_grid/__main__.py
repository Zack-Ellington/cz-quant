"""python -m param_grid {catalog,prior,tape_filter,grid} ...

Going through the package keeps each module's own name in the pickled working files.
"""
import sys

from param_grid import catalog, grid, prior, tape_filter

COMMANDS = {"catalog": catalog.main, "prior": prior.main, "tape_filter": tape_filter.main, "grid": grid.main}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[sys.argv.pop(1)]()
