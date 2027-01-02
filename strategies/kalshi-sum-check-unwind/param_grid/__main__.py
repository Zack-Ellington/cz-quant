"""python -m param_grid {catalog,prior,tape_filter,grid,history_fetch,history_gaps,history_trial,early_sale} ...

Going through the package keeps each module's own name in the pickled working files.
"""
import sys

from param_grid import catalog, early_sale, grid, history_fetch, history_gaps, history_trial, prior, tape_filter

COMMANDS = {"catalog": catalog.main, "prior": prior.main, "tape_filter": tape_filter.main, "grid": grid.main,
            "history_fetch": history_fetch.main, "history_gaps": history_gaps.main, "history_trial": history_trial.main,
            "early_sale": early_sale.main}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[sys.argv.pop(1)]()
