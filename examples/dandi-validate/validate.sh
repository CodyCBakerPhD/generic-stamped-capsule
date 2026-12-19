#!/bin/bash
# The whole operation: validate a Dandiset, and summarize the results.
#
# It reads the Dandiset like any directory of files. The framework streams their content, so no
# option of `dandi validate` has to.
#
# Usage: validate.sh DANDISET_DIRECTORY
set -euo pipefail

DANDISET_DIRECTORY="$1"
RESULTS_FILE="derivatives/validation.jsonl"
export DANDI_NO_ET=1

# `dandi validate` exits 1 whenever it reports an error, which is still a completed validation. It
# writes --output only once every file has been validated, so that file is what marks completion.
status=0
dandi validate --min-severity INFO --format json_lines --output "$RESULTS_FILE" "$DANDISET_DIRECTORY" || status=$?
if [ ! -f "$RESULTS_FILE" ] || [ "$status" -gt 1 ]; then
    echo "dandi validate did not complete (exit code ${status})." >&2
    exit $(( status == 0 ? 1 : status ))
fi

# Reloaded with --summary, `dandi validate` prints the summary after the results, of which
# --max-per-group 0 shows none.
status=0
dandi validate --load "$RESULTS_FILE" --min-severity INFO --max-per-group 0 --summary > derivatives/summary_output.txt || status=$?
if [ "$status" -gt 1 ]; then
    echo "dandi validate could not summarize the results (exit code ${status})." >&2
    exit "$status"
fi
sed -n '/^--- Validation Summary ---$/,$p' derivatives/summary_output.txt > derivatives/validation_summary.txt
rm derivatives/summary_output.txt
