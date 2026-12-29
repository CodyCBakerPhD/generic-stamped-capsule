"""
Write the summary of a validation's results, as `dandi validate --summary` prints it.

Usage: python summarize.py RESULTS SUMMARY
"""

import io
import pathlib
import sys

from dandi.cli.cmd_validate import _print_summary
from dandi.validate._io import load_validation_jsonl

results_path, summary_path = sys.argv[1:]
summary = io.StringIO()
_print_summary(load_validation_jsonl([results_path]), summary)
with pathlib.Path(summary_path).open("w") as file:
    file.write(summary.getvalue().lstrip("\n"))
