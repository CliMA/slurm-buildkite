#!/usr/bin/env python3
"""Keep buildkite jobs off the GPUs listed in BUILDKITE_EXCLUDE_GPUS.

Slurm cannot exclude a GPU by index, so a job checks the GPUs it was given
before it starts the buildkite agent, and gives back an excluded one:

- If enough allowed GPUs are free, the job renames itself, which hides it from
  bin/poll.py, and keeps the excluded GPU while poll.py submits a replacement.
  The replacement therefore cannot be given the same GPU.
- Otherwise the job requeues itself in a held state, which frees the GPU at
  once. poll.py releases it later (see SlurmJobScheduler.release_held_jobs).

BUILDKITE_EXCLUDE_GPUS holds comma-separated indices or ranges, e.g. "1,7", as
numbered by nvidia-smi and Slurm's IDX (not the N in /dev/nvidiaN). It only
supports clusters with a single GPU node.

Run by bin/schedule_job.sh. The exit code says what the job should do next.
"""
import os
import re
import subprocess
import sys
import time

START_AGENT = 0  # also what the caller does if this script crashes
EXIT_JOB = 75    # the job was held or replaced
NEVER_FITS = 76  # the job needs more GPUs than are allowed

JOB_NAME = "buildkite"       # the name poll.py looks for
HOLDER_NAME = "bk_gpu_hold"
HOLD_SECONDS = 150           # two polls, plus time for the replacement to start
CHECK_SECONDS = 5


def parse_indices(text):
    """'0-2,7' -> {0, 1, 2, 7}"""
    indices = set()
    for part in filter(None, (p.strip() for p in text.split(','))):
        first, _, last = part.partition('-')
        indices.update(range(int(first), int(last or first) + 1))
    return indices


def excluded_gpus():
    return parse_indices(os.environ.get('BUILDKITE_EXCLUDE_GPUS', ''))


def run(*cmd):
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE,
                          universal_newlines=True).stdout


def gres_indices(text):
    """All GPU indices in Slurm's 'gpu:A100:2(IDX:0,3)' notation."""
    indices = set()
    for found in re.findall(r'gpu[^\s()]*\(IDX:([\d,-]+)\)', text):
        indices |= parse_indices(found)
    return indices


def node_gpus(node):
    """(all, used) GPU indices of a node."""
    text = run('scontrol', 'show', 'node', node, '--details')
    count = sum(int(n) for n in re.findall(
        r'gpu(?::[^:,\s()]+)?:(\d+)', re.search(r'^\s*Gres=(.*)$', text, re.M).group(1)))
    used = re.search(r'^\s*GresUsed=(.*)$', text, re.M).group(1)
    return set(range(count)), gres_indices(used)


def job_gpus(job_id):
    return gres_indices(run('scontrol', 'show', 'job', job_id, '--details'))


def replacement_running(comment):
    running = run('squeue', '--noheader', '--me', f'--name={JOB_NAME}',
                  '--states=RUNNING', '--format=%k')
    return comment in running.splitlines()


def give_back(job_id, enough_free):
    if not enough_free:
        print("Not enough allowed GPUs are free: requeueing in a held state", flush=True)
        run('scontrol', 'requeuehold', job_id)
        time.sleep(60)  # Slurm kills the job here
        return

    print("Keeping these GPUs until a replacement job starts", flush=True)
    comment = run('squeue', '--noheader', '-j', job_id, '--format=%k').strip()
    run('scontrol', 'update', f'JobId={job_id}', f'JobName={HOLDER_NAME}')
    deadline = time.monotonic() + HOLD_SECONDS
    while time.monotonic() < deadline and not replacement_running(comment):
        time.sleep(CHECK_SECONDS)


def main():
    excluded = excluded_gpus()
    if not excluded:
        return START_AGENT
    job_id = os.environ['SLURM_JOB_ID']
    mine = job_gpus(job_id)
    if not mine & excluded:
        return START_AGENT

    every, used = node_gpus(os.environ['SLURMD_NODENAME'])
    allowed = every - excluded
    print(f"Slurm assigned GPUs {sorted(mine)}, but {sorted(excluded)} are excluded", flush=True)
    if len(mine) > len(allowed):
        return NEVER_FITS

    try:
        give_back(job_id, enough_free=len(allowed - used) >= len(mine))
    except subprocess.CalledProcessError as e:
        # Still exit: poll.py submits the job again once this one is gone
        print(f"Slurm command failed: {e}", flush=True)
    return EXIT_JOB


if __name__ == '__main__':
    sys.exit(main())
