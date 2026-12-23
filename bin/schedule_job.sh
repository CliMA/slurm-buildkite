#!/bin/bash

PATH="${BUILDKITE_PATH}/bin:$PATH"

# Modules loaded here work in buildkite, but it is best to load modules 
# within the agent once the cluster-specific script has been sourced

# queue and modules are used for the environment hook, and error is used for the error hook
# the rest are unused
TAGS="queue=${BUILDKITE_QUEUE}"
if [ $# -ge 2 ]; then
    TAGS="$TAGS,modules=$2"
fi
if [ $# -ge 3 ]; then
    TAGS="$TAGS,error=$3"
fi

# Give back GPUs that buildkite must not use, before the agent takes the job
if [ -n "${BUILDKITE_EXCLUDE_GPUS:-}" ]; then
    "${BUILDKITE_PATH}/bin/excluded_gpus.py"
    case $? in
        0) ;;
        # 75: the job was held or replaced. 128 and up: Slurm is killing the job
        75|12[89]|1[3-9]?|2??) exit 0 ;;
        76) TAGS="$TAGS,error=Job needs more GPUs than buildkite may use on this cluster" ;;
        *) echo "Warning: GPU exclusion check failed, starting the job anyway" ;;
    esac
fi

ls -l "${BUILDKITE_PATH}/bin/buildkite-agent"

"${BUILDKITE_PATH}/bin/buildkite-agent" start \
  --name "$BUILDKITE_QUEUE-$1-%n" \
  --config "${BUILDKITE_PATH}/buildkite-agent.cfg" \
  --acquire-job "$1" \
  --tags "$TAGS"
