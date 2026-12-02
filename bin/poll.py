#!/usr/bin/env python3
import logging
# setup root logger
logger = logging.Logger('poll')
handler = logging.StreamHandler()
# For debug statements: handler.setLevel(logging.DEBUG)
handler.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s - %(levelname)s: %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)

import os
import re
from datetime import date, datetime
from os.path import join as joinpath

from buildkite import all_started_builds, all_canceled_builds, build_url
from buildkite import get_buildkite_job_tags, BUILDKITE_PATH, BUILDKITE_QUEUE
import job_schedulers
from job_schedulers import job_gpu_count

# Time window to query buildkite jobs
NHOURS = 96

# Max concurrent Slurm jobs (pending + running) per buildkite pipeline slug.
# All jobs share one service account, so a single pipeline flooding the queue
# with high-priority (often un-runnable) jobs can consume the entire per-user
# backfill window (bf_max_job_user) and starve every other pipeline. Capping
# per-pipeline occupancy keeps the shared window populated with runnable work.
# A job over the cap is left 'scheduled' in buildkite and reconsidered next poll.
# Per-pipeline overrides go in PIPELINE_LIMITS; everything else uses the default.
DEFAULT_PIPELINE_LIMIT = float("inf")  # no cap unless the pipeline is listed below
PIPELINE_LIMITS = {
    "oceananigans-distributed": 3,
}

# Max GPUs held by submitted (pending + running) Slurm jobs per build creator,
# across all pipelines. Slurm cannot enforce this itself because every job runs
# under the shared service account. A GPU job that would push its creator over
# the cap is left 'scheduled' in buildkite and reconsidered next poll. A creator
# holding no GPUs can always submit one job, so a job requesting more GPUs than
# the cap still runs, alone. Every pipeline is capped except those whose slug
# is in CREATOR_UNCAPPED_PIPELINES. Builds on those pipelines, builds
# without a creator, scheduled builds (e.g. nightlies), and builds on their
# pipeline's default branch are neither capped nor counted toward their
# creator's cap.
# The cap applies only during weekday working hours (Pacific time); outside
# them there is no cap.
# Lowering the cap never cancels jobs: a creator already over it keeps their
# jobs but submits nothing new until they drop below it.
# The cap only runs on the queues in CREATOR_CAPPED_QUEUES; elsewhere every job
# is submitted as before.
CREATOR_CAPPED_QUEUES = {"clima"}
CREATOR_CAP_ENABLED = BUILDKITE_QUEUE in CREATOR_CAPPED_QUEUES
CAP_TIMEZONE = "America/Los_Angeles"  # Pacific time, PST or PDT
WORKDAY_HOURS = (8, 18)  # [start, end) local hour, Monday to Friday
WORKDAY_CREATOR_GPU_LIMIT = 2
CREATOR_UNCAPPED_PIPELINES = {  # pipeline slugs
    "climacoupler-coarse-nightly-amip",
    "climacoupler-amip",
    "climaland-long-runs",
    "climaatmos-gpulongruns",
    "climacoupler-longruns",
}

def is_working_hours(now=None):
    """Whether the given time (default: now) falls in WORKDAY_HOURS on a
    weekday, in CAP_TIMEZONE."""
    # Imported here so queues without the cap do not need Python 3.9+
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(CAP_TIMEZONE)
    local = (now or datetime.now(tz)).astimezone(tz)
    start, end = WORKDAY_HOURS
    return local.weekday() < 5 and start <= local.hour < end

def creator_gpu_limit(working_hours):
    """GPU cap per creator: WORKDAY_CREATOR_GPU_LIMIT during working hours;
    no cap outside them."""
    if not working_hours:
        return float("inf")
    return WORKDAY_CREATOR_GPU_LIMIT

def capped_creator(build):
    """Email of the creator whose GPU cap applies to this build, or None if the
    cap is off on this queue, the pipeline is in CREATOR_UNCAPPED_PIPELINES,
    the build is scheduled, the build has no creator, or it runs on its
    pipeline's default branch."""
    if not CREATOR_CAP_ENABLED or build.get('source') == 'schedule':
        return None
    pipeline = build.get('pipeline') or {}
    if pipeline.get('slug') in CREATOR_UNCAPPED_PIPELINES:
        return None
    default_branch = pipeline.get('default_branch')
    if default_branch and build.get('branch') == default_branch:
        return None
    # Creator's email (BUILDKITE_BUILD_CREATOR_EMAIL), or None if creator is null
    return (build.get('creator') or {}).get('email')

def pipeline_slug_from_url(url):
    """Extract the buildkite pipeline slug from a job/build web_url, e.g.
    'https://buildkite.com/clima/climacoupler-ci/builds/9247#...' -> 'climacoupler-ci'."""
    match = re.search(r'buildkite\.com/[^/]+/([^/?#]+)', url or '')
    return match.group(1) if match else None

try:
    scheduler = job_schedulers.get_job_scheduler()

    current_jobs = scheduler.current_jobs(logger)
    logger.info(f"Current jobs (submitted or started): {len(current_jobs)}")
    logger.debug(f"Current jobs: {current_jobs}")

    # Count active (submitted + running) Slurm jobs per pipeline, so we can
    # enforce per-pipeline concurrency caps below. Updated in-loop as we submit.
    pipeline_counts = {}
    for url, slurm_ids in current_jobs.items():
        slug = pipeline_slug_from_url(url)
        if slug:
            pipeline_counts[slug] = pipeline_counts.get(slug, 0) + len(slurm_ids)

    # poll the buildkite API to check if there are any scheduled/running builds
    builds = all_started_builds(NHOURS)

    # Count GPUs held by each creator's active Slurm jobs, so we can enforce
    # per-creator GPU caps below. Updated in-loop as we submit.
    working_hours = CREATOR_CAP_ENABLED and is_working_hours()
    creator_gpus = {}
    for build in builds:
        creator = capped_creator(build)
        if creator is None:
            continue
        for job in build['jobs']:
            if job.get('web_url') in current_jobs:
                creator_gpus[creator] = creator_gpus.get(creator, 0) + job_gpu_count(job)

    # Accumulate jobs to be canceled in one batch 
    jobs_to_cancel = []
    # loop over all scheduled and running builds for all pipelines in the buildkite org.
    # Buildkite returns builds newest first; iterate oldest first so that when a
    # cap is reached, older builds get the free slots before newer ones.
    for build in reversed(builds):

        pipeline = build['pipeline']
        pipeline_name = pipeline['name']

        # for all jobs in this build
        for job in build['jobs']:

            # jobid, jobtype are attributes in every job object
            jobid, jobtype = job['id'], job['type']

            # don't schedule non-script jobs on slurm
            if jobtype != 'script':
                continue

            # this job is a script job, check if it has a scheduled state
            # and not submitted as slurm job
            # valid states: running, scheduled, passed, failed, blocked,
            #               canceled, canceling, skipped, not_run, finished
            # https://buildkite.com/docs/pipelines/defining-steps#build-states
            jobstate = job['state']
            buildkite_url = job['web_url']

            # Cancel jobs marked by buildkite as 'canceled'
            if jobstate == 'canceled':
                if buildkite_url in current_jobs:
                    logger.debug(f"Cancel job: {buildkite_url}")
                    jobs_to_cancel.append(current_jobs[buildkite_url])
                continue

            # jobstate is not pending, or a scheduled job (but not running yet)
            # is already submitted to slurm
            if jobstate != 'scheduled' or buildkite_url in current_jobs:
                continue

            # Directory containing slurm logs for given build
            log_dir = joinpath(
                BUILDKITE_PATH,
                'logs',
                f'{date.today()}',
                f"build_{build['id']}",
            )

            job_tags = get_buildkite_job_tags(job)
            queue = job_tags.get('queue', None)

            # Create the directory prefix if it does not exist
            if not os.path.isdir(log_dir):
                build_link = build_url(pipeline_name, build['number'])
                logger.info(f"New build on `{queue}`: {pipeline_name} - {build_link}")
                os.mkdir(log_dir)

            # Only log jobs on current queue unless debugging or missing queue
            if queue is None:
                logger.error(f"New job missing queue. Pipeline: {pipeline_name}, {buildkite_url}")
                continue
            elif queue == BUILDKITE_QUEUE:
                # Enforce per-pipeline concurrency cap. A deferred job stays
                # 'scheduled' in buildkite and is reconsidered on the next poll.
                slug = pipeline_slug_from_url(buildkite_url)
                limit = PIPELINE_LIMITS.get(slug, DEFAULT_PIPELINE_LIMIT)
                if limit is not None and pipeline_counts.get(slug, 0) >= limit:
                    logger.info(
                        f"Deferring job, pipeline '{slug}' at cap {limit}: {buildkite_url}"
                    )
                    continue
                # Enforce per-creator GPU cap, deferring the same way.
                creator = capped_creator(build)
                gpus = job_gpu_count(job)
                if creator is not None and gpus > 0:
                    held = creator_gpus.get(creator, 0)
                    creator_limit = creator_gpu_limit(working_hours)
                    if held > 0 and held + gpus > creator_limit:
                        logger.info(
                            f"Deferring job, creator '{creator}' holds {held} of "
                            f"{creator_limit} GPUs: {buildkite_url}"
                        )
                        continue
                logger.info(f"New job: {pipeline_name}, {buildkite_url}")
                if scheduler.submit_job(logger, log_dir, job) is None:
                    continue
                # Count this submission so the caps hold within a single poll pass
                pipeline_counts[slug] = pipeline_counts.get(slug, 0) + 1
                if creator is not None:
                    creator_gpus[creator] = creator_gpus.get(creator, 0) + gpus

    # Cancel jobs in canceled builds
    canceled_builds = all_canceled_builds()

    for build in canceled_builds:
        for job in build['jobs']:
            if job['type'] == 'script':
                buildkite_url = job['web_url']
                if buildkite_url in current_jobs:
                    jobs_to_cancel.append(current_jobs[buildkite_url])

    # Cancel individually marked hpc jobs in one call
    if jobs_to_cancel:
        logger.debug(f"Jobs to cancel: {jobs_to_cancel}")
        scheduler.cancel_jobs(logger, jobs_to_cancel)

except Exception:
    logger.error("Caught exception during poll",  exc_info=True)
