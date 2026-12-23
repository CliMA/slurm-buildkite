import subprocess
import dbm
from datetime import datetime
import os
from os.path import join as joinpath
import re
import shutil
from buildkite import get_buildkite_job_tags, BUILDKITE_EXCLUDE_NODES
from buildkite import BUILDKITE_PATH, BUILDKITE_QUEUE
import excluded_gpus

DEFAULT_SCHEDULER = os.environ.get('JOB_SYSTEM', 'slurm')
DEFAULT_TIMELIMIT = '1:05:00'

# Map from buildkite queue to slurm partition or PBS queue
DEFAULT_PARTITIONS = {"gcp": "a3,a3mega", "derecho": "preempt@desched1", "test": "batch", "clima": "batch", "central": "expansion"}
DEFAULT_GPU_PARTITIONS = {"gcp": "a3,a3mega", "derecho": "preempt@desched1", "test": "batch", "clima": "batch", "central": "gpu"}
DEFAULT_PARTITION = os.environ.get("SLURM_DEFAULT_PARTITION", "default")

# Map from buildkite queue to HPC reservation
DEFAULT_RESERVATIONS = { "central": "clima_cpu", "derecho": "UCIT0011"}
DEFAULT_GPU_RESERVATIONS = {"central": "clima", "derecho": "UCIT0011"}
# list of clusters with no reservations
NO_RESERVATION_QUEUES = {"clima", "gcp"}
# Map from buildkite queue to PBS server
DEFAULT_PBS_SERVERS = {"derecho": "desched1"}

# Default GPU type per queue, used to set --gres=gpu:type:N
# GPU type can be overridden by explicitly setting slurm_gres
# Queues not listed here will not have a default GPU type applied
DEFAULT_GPU_TYPES = {"central": "p100"}

# Slurm's reason for a job that `scontrol requeuehold` put back in the queue
HELD_REASON = "job requeued in held state"

# Search for the word "gpu" in the given dict
def gpu_is_requested(scheduler_tags):
    found = any("gpu" in key or "gpu" in value for key, value in scheduler_tags.items())
    return found

def parse_gpu_count(value):
    """GPU count from a Slurm GPU option value, which may name a type:
    '4' -> 4, 'h100:8' -> 8. Raises ValueError if there is no integer count."""
    return int(str(value).rsplit(':', 1)[-1])

# Determine the number of GPUs requested from slurm_keys
def get_gpu_count(slurm_keys):
    """
    Extract GPU count from slurm_keys. Checks in order:
    1. slurm_gpus (total GPUs)
    2. slurm_gpus_per_task * slurm_ntasks
    3. slurm_gpus_per_node * slurm_nodes
    6. Default to 1 if no GPU count is found
    """
    # Check for explicit total GPU count
    if 'slurm_gpus' in slurm_keys:
        return int(slurm_keys['slurm_gpus'])

    # Check for gpus_per_task with ntasks
    if 'slurm_gpus_per_task' in slurm_keys:
        gpus_per_task = int(slurm_keys['slurm_gpus_per_task'])
        ntasks = int(slurm_keys.get('slurm_ntasks', 1))
        return gpus_per_task * ntasks

    # Check for gpus_per_node with nodes
    if 'slurm_gpus_per_node' in slurm_keys:
        gpus_per_node = int(slurm_keys['slurm_gpus_per_node'])
        nodes = int(slurm_keys.get('slurm_nodes', 1))
        return gpus_per_node * nodes

    # Default to 1 (only called when GPU is requested, so we need at least 1)
    return 1

def min_node_count(slurm_keys):
    """Minimum node count from `slurm_nodes`, which Slurm takes as N or
    min-max: '2' -> 2, '2-4' -> 2. Returns 1 if unset or unparseable."""
    nodes = slurm_keys.get('slurm_nodes', '1').split('-', 1)[0]
    return int(nodes) if nodes.isdigit() and int(nodes) > 0 else 1

def min_task_count(slurm_keys, nodes):
    """Task count from `slurm_ntasks`, else `slurm_ntasks_per_node` * nodes,
    else 1. Raises ValueError if the tag present is not an integer."""
    if 'slurm_ntasks' in slurm_keys:
        return int(slurm_keys['slurm_ntasks'])
    if 'slurm_ntasks_per_node' in slurm_keys:
        return int(slurm_keys['slurm_ntasks_per_node']) * nodes
    return 1

def job_gpu_count(job):
    """Number of GPUs a buildkite job requests through its slurm_* agent tags,
    or 0 for a CPU-only job. Checks, in order: an explicit `slurm_gres` count
    such as 'gpu:p100:4' (per node), `slurm_gpus` (total),
    `slurm_gpus_per_task` * tasks, and `slurm_gpus_per_node` * nodes. A node
    range such as `slurm_nodes=2-4` counts as its minimum. A GPU job whose
    tags hold no parseable count counts as 1, so one malformed job cannot
    abort a whole poll."""
    slurm_keys = {k: v for k, v in get_buildkite_job_tags(job).items() if k.startswith('slurm_')}
    if not gpu_is_requested(slurm_keys):
        return 0
    nodes = min_node_count(slurm_keys)
    gres = slurm_keys.get('slurm_gres', '')
    if gres.startswith('gpu'):
        count = gres.split(':')[-1]
        if count.isdigit():
            # --gres is per node, so a multi-node job holds count * nodes GPUs
            return int(count) * nodes
    try:
        if 'slurm_gpus' in slurm_keys:
            return parse_gpu_count(slurm_keys['slurm_gpus'])
        if 'slurm_gpus_per_task' in slurm_keys:
            return parse_gpu_count(slurm_keys['slurm_gpus_per_task']) * min_task_count(slurm_keys, nodes)
        if 'slurm_gpus_per_node' in slurm_keys:
            return parse_gpu_count(slurm_keys['slurm_gpus_per_node']) * nodes
    except ValueError:
        pass
    return 1

# Determine the explicitly-requested GPU type from slurm_gres, if any
def get_gpu_type(slurm_keys):
    """
    Return the GPU type from an explicit slurm_gres tag, e.g.
    'gpu:p100:4' -> 'p100', 'gpu:nvidia_l40s:1' -> 'nvidia_l40s'.
    Returns None if slurm_gres is unset or specifies no type (e.g. 'gpu:1'),
    in which case the queue's default GPU type applies.
    """
    gres = slurm_keys.get('slurm_gres')
    if not gres:
        return None
    parts = gres.split(':')
    # gpu:<type>:<count> -> parts[1] is the type; gpu:<count> has no type
    if len(parts) >= 3:
        return parts[1]
    return None

def set_reservation(queue, slurm_keys):
    """Fill in `slurm_reservation` from the queue defaults, honoring an explicit
    `slurm_reservation: false` as a request for none.

    The GPU reservation is FLEX, so a job holding it may also use resources
    outside it. Attaching it never restricts where the job can run, whatever its
    size, so every GPU job gets it. A job that explicitly asks for a GPU type
    other than the queue default does not, since the reservation's nodes can
    never satisfy that request."""
    if slurm_keys.get("slurm_reservation", "").lower() == "false":
        del slurm_keys['slurm_reservation']
        return
    if 'slurm_reservation' in slurm_keys or queue in NO_RESERVATION_QUEUES:
        return

    if not gpu_is_requested(slurm_keys):
        reservation = DEFAULT_RESERVATIONS.get(queue)
        if reservation:
            slurm_keys['slurm_reservation'] = reservation
        return

    default_gpu_type = DEFAULT_GPU_TYPES.get(queue)
    gpu_type = get_gpu_type(slurm_keys)
    if default_gpu_type and gpu_type and gpu_type != default_gpu_type:
        return
    reservation = DEFAULT_GPU_RESERVATIONS.get(queue)
    if reservation:
        slurm_keys['slurm_reservation'] = reservation

def set_gres(queue, slurm_keys):
    """Fill in `slurm_keys["slurm_gres"]` with the queue's default GPU type.
    No-op unless the job asks for a GPU, the queue has a default GPU type, and
    the job set no `slurm_gres` of its own."""
    default_gpu_type = DEFAULT_GPU_TYPES.get(queue)
    if not gpu_is_requested(slurm_keys) or not default_gpu_type:
        return
    if 'slurm_gres' in slurm_keys:
        return

    gpu_count = get_gpu_count(slurm_keys)
    slurm_keys['slurm_gres'] = f"gpu:{default_gpu_type}:{gpu_count}"
    # --gpus, --gpus-per-task, and --gpus-per-node all conflict with --gres
    slurm_keys.pop('slurm_gpus', None)
    slurm_keys.pop('slurm_gpus_per_task', None)
    slurm_keys.pop('slurm_gpus_per_node', None)

class JobScheduler:
    def submit_job(self, logger, build_log_dir, job):
        """Submit a buildkite job. Returns the scheduler's job ID, or None if
        submission failed."""
        raise NotImplementedError("Subclass must implement submit_job")

    def cancel_jobs(self, logger, job_ids):
        raise NotImplementedError("Subclass must implement cancel_jobs")

    def current_jobs(self, logger):
        raise NotImplementedError("Subclass must implement current_jobs")

    def release_held_jobs(self, logger):
        """Retry jobs that gave back an excluded GPU. Only Slurm needs this."""

class SlurmJobScheduler(JobScheduler):
    def submit_job(self, logger, build_log_dir, job):
        job_id = job['id']
        buildkite_url = job['web_url']
        tags = get_buildkite_job_tags(job)
        queue = tags['queue']
        cmd = [
            'sbatch',
            '--parsable',
            "--job-name=buildkite",
            f'--comment={buildkite_url}',
            f"--output={joinpath(build_log_dir, 'slurm-%j.log')}",
        ]
        slurm_keys = {k: v for k, v in tags.items() if k.startswith('slurm_')}

        set_reservation(queue, slurm_keys)
        set_gres(queue, slurm_keys)

        for key, value in slurm_keys.items():
            cmd.append(self.format_resource(key, value))

        # Set partition depending on if a GPU has been requested
        # Fallback to 'default' if there is no default partition
        if gpu_is_requested(slurm_keys):
            default_partition = DEFAULT_GPU_PARTITIONS.get(queue, DEFAULT_PARTITION)
        else:
            default_partition = DEFAULT_PARTITIONS.get(queue, DEFAULT_PARTITION)

        agent_partition = tags.get('partition', default_partition)
        cmd.append(f"--partition={agent_partition}")

        use_exclude = tags.get('exclude', 'true')
        if use_exclude == 'true' and BUILDKITE_EXCLUDE_NODES:
            cmd.append(f"--exclude={BUILDKITE_EXCLUDE_NODES}")

        if "slurm_time" not in slurm_keys:
            cmd.append(f"--time={DEFAULT_TIMELIMIT}")

        cmd.append(joinpath(BUILDKITE_PATH, 'bin/schedule_job.sh'))
        cmd.append(job_id)

        modules = tags.get('modules', "")
        if modules != "":
            cmd.append(modules)

        logger.debug(f"Slurm command: {' '.join(cmd)}")
        try:
            result = subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True
            )
            slurm_job_id = int(result.stdout)
            log_path = joinpath(build_log_dir, f'slurm-{slurm_job_id}.log')
            logger.info(f"Slurm job submitted, ID: {slurm_job_id}, log: {log_path}")
            return slurm_job_id

        except subprocess.CalledProcessError as e:
            # TODO: Run a minimal failing slurm job to return the error to buildkite
            logger.error(
                f"Slurm error during job submission, retcode={e.returncode}:\n{e.stderr}"
            )

            error_cmd = [
                'sbatch',
                '--parsable',
                "--job-name=bk_error",
                "--time=00:01:00",
                "--ntasks=1",
                f'--comment={buildkite_url}',
                f"--output={joinpath(build_log_dir, 'slurm-%j.log')}",
            ]
            
            default_reservation = DEFAULT_RESERVATIONS.get(queue, None)
            if default_reservation:
                error_cmd.append(f"--reservation={default_reservation}")
            error_cmd.append(joinpath(BUILDKITE_PATH, 'bin/schedule_job.sh'))
            error_cmd.append(job_id)
            error_cmd.append("")
            error_cmd.append(e.stderr)
            try:
                subprocess.run(
                    error_cmd,
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True
                )
            except:
                logger.error("Failed to submit error job to Slurm")
            return None

    def cancel_jobs(self, logger, job_ids):
        cmd = ['scancel', '--name=buildkite']
        # Flatten list of lists
        cmd.extend([x for sublist in job_ids for x in sublist])
        try:
            logger.info(f"Canceling {len(job_ids)} Slurm jobs")
            logger.debug(cmd)
            subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"Error when canceling Slurm jobs: {' '.join(e.cmd)}")
            logger.error(f"Return code: {e.returncode}")
            logger.error(f"stdout: {e.stdout}")
            logger.error(f"stderr: {e.stderr}")

    def current_jobs(self, logger):
        squeue = subprocess.run(['squeue',
                            '--name=buildkite',
                            '--noheader',
                            '--format=%k,%A'],
                        stdout=subprocess.PIPE)

        current_jobs = dict()

        for line in squeue.stdout.decode('utf-8').splitlines():
            buildkite_url, slurm_job_id = line.split(',', 1)
            current_jobs.setdefault(buildkite_url, []).append(slurm_job_id)

        for url in current_jobs.keys():
            if len(current_jobs[url]) > 1:
                logger.warning(f"{url} has multiple slurmjobs: {current_jobs[url]})")

        return current_jobs

    def release_held_jobs(self, logger):
        """Release jobs that excluded_gpus.py requeued in a held state: one per
        free allowed GPU, oldest first, and all of them every 10 minutes. On a
        busy cluster a GPU is rarely free at the moment of a poll, so without
        the timed release held jobs could wait forever behind pending ones."""
        if not excluded_gpus.excluded_gpus():
            return
        try:
            squeue = excluded_gpus.run(
                'squeue', '--noheader', '--me', '--name=buildkite',
                '--states=PENDING', '--sort=i', '--format=%A,%r')
            held = [line.split(',')[0] for line in squeue.splitlines()
                    if line.endswith(HELD_REASON)]
            if not held:
                return
            if datetime.now().minute % 10 != 0:
                every, used = excluded_gpus.node_gpus(os.uname().nodename.split('.')[0])
                held = held[:len(every - excluded_gpus.excluded_gpus() - used)]
            for job_id in held:
                logger.info(f"Releasing job held for an allowed GPU: {job_id}")
                excluded_gpus.run('scontrol', 'release', job_id)
        except Exception:
            logger.error("Failed to release held jobs", exc_info=True)

    def format_resource(self, key, value):
        key = key.split('slurm_', 1)[1].replace('_', '-')
        # If the value is 'true', we know this is a flag instead of an argument
        if value.lower() == 'true':
            return f"--{key}"
        else:
            return f"--{key}={value}"

DATABASE_FILE = "jobs.db"  # Dict database, maps from pbs jobid to buildkite job url

class PBSJobScheduler(JobScheduler):
    def submit_job(self, logger, build_log_dir, job):
        job_id = job['id']
        buildkite_url = job['web_url']
        tags = get_buildkite_job_tags(job)
        buildkite_queue = tags['queue']
        
        # TODO: Retried jobs currently append their log to the existing one
        log_file = joinpath(build_log_dir, f"{job_id}.log")

        cmd = [
            'qsub',
            '-V',               # Inherit environment variables
            '-m', 'n',          # No mail
            '-j', 'oe',         # Output stdout and stderr
            '-N', 'buildkite',  # Job name
            '-o',  log_file,
        ]
        pbs_tags = {k: v for k, v in tags.items() if k.startswith('pbs_')}
        for key, value in pbs_tags.items():
            cmd.extend(self.format_resource(key.split('pbs_', 1)[1], value))

        default_reservation = DEFAULT_RESERVATIONS.get(buildkite_queue, None)
        if "pbs_A" not in pbs_tags and default_reservation:
            cmd.extend(["-A", default_reservation])

        if 'pbs_q' not in pbs_tags:
            if gpu_is_requested(pbs_tags):
                default_pbs_queue = DEFAULT_GPU_PARTITIONS[buildkite_queue]
            else:
                default_pbs_queue = DEFAULT_PARTITIONS[buildkite_queue]
            cmd.extend(["-q", default_pbs_queue])

        if 'pbs_l_walltime' not in pbs_tags:
            cmd.extend(["-l", f"walltime={DEFAULT_TIMELIMIT}"])
        cmd.extend(["--", joinpath(BUILDKITE_PATH, 'bin/schedule_job.sh'), job_id])

        modules = tags.get('modules', "")
        if modules != "":
            cmd.append(modules)

        logger.debug(f"PBS command: {' '.join(cmd)}")
        try:
            ret = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"PBS job submission failed: {(' ').join(e.cmd)}")
            logger.error(f"Return code: {e.returncode}")
            logger.error(f"stderr: {e.stderr}")
            return None


        pbs_job_id = self.parse_job_id(ret.stdout)
        if pbs_job_id:
            logger.info(f"Submitted PBS job {pbs_job_id}, log {log_file}")
            try:
                with dbm.open(DATABASE_FILE, 'w') as db:
                    db[buildkite_url] = pbs_job_id
            except dbm.error as e:
                logger.error(f"Failed to add job to database: {e}")
            return pbs_job_id
        else:
            logger.error(f"Failed to parse PBS job ID from output: {ret.stdout}")
            return None

    # Returns all current jobs, removing those which don't have a running PBS job    
    def current_jobs(self, logger):
        current_jobs = {}
        try:
            with dbm.open(DATABASE_FILE, 'c') as db:
                for k in db.keys():
                    current_jobs[k.decode()] = db[k].decode()
        except dbm.error as e:
            logger.error(f"Failed to read from database: {e}")
            return {}

        try:
            default_pbs_server = DEFAULT_PBS_SERVERS[BUILDKITE_QUEUE]
            qstat_output = subprocess.check_output(['qstat', f'@{default_pbs_server}'], universal_newlines=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to retrieve PBS job status: {e}")
            return current_jobs

        # Get active PBS job table, strip away header and footer
        all_pbs_jobs = qstat_output.split('\n')[2:-1]
        active_pbs_jobs = []
        for job in all_pbs_jobs:
            [job_id, job_name, user, time, state, queue] = job.split()
            if job_name == "buildkite":
                active_pbs_jobs.append(job_id.split('.')[0])
        logger.debug(f"Active PBS jobs: {active_pbs_jobs}")
        # Remove jobs that are no longer running on PBS
        try:
            with dbm.open(DATABASE_FILE, 'w') as db:
                for job_id in list(current_jobs.values()):
                    if job_id not in active_pbs_jobs:
                        logger.debug(f"Removing completed job from database: {job_id}")
                        for k in db.keys():
                            if db[k].decode() == job_id:
                                del current_jobs[k.decode()]
                                del db[k]
                                break

        except dbm.error as e:
            logger.error(f"Failed to remove completed jobs from database: {e}")

        return current_jobs

    def cancel_jobs(self, logger, job_ids):
        logger.debug(f"Canceling PBS jobs: {', '.join(job_ids)}")
        cmd = ["qdel"] + job_ids
        
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"Error when canceling jobs: {' '.join(e.cmd)}")
            logger.error(f"Return code: {e.returncode}")
            logger.error(f"stderr: {e.stderr}")
        try:
            with dbm.open(DATABASE_FILE, 'w') as current_jobs:
                for job_id in job_ids:
                    if job_id in current_jobs:
                        del current_jobs[job_id]
                        logger.info(f"Removed job {job_id} from database")
        except dbm.error as e:
            logger.error(f"Failed to update database after canceling jobs: {e}")

    def format_resource(self, key, value):
        if key.startswith('l_'):
            return ["-l", f"{key[2:]}={value}"]
        elif value.lower() == 'true':
            return [f"--{key}"]
        else:
            return [f"-{key}", value]

    def parse_job_id(self, output):
        job_id_match = re.search(r'^(\d+)', output)
        if job_id_match:
            return job_id_match.group(1)
        return None

# Detect job scheduler by checking system executables and files.
def get_job_scheduler():
    # Check for SLURM
    if any([
        shutil.which('sinfo'),
        shutil.which('srun'),
        shutil.which('sbatch'),
        os.path.exists('/etc/slurm/slurm.conf')
    ]):
        return SlurmJobScheduler()
    
    # Check for PBS
    if any([
        shutil.which('qstat'),
        shutil.which('pbsnodes'),
        shutil.which('qsub'),
    ]):
        return PBSJobScheduler()

    raise ValueError("Could not detect job scheduler.")
