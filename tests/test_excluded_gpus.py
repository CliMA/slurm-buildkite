"""Tests for bin/excluded_gpus.py, its use in schedule_job.sh, and the release of held jobs.

Run with: python3 -m unittest tests/test_excluded_gpus.py

Slurm and the buildkite agent are replaced by small scripts that record their arguments.
"""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
sys.path.insert(0, BIN)
import excluded_gpus  # noqa: E402

URL = "https://buildkite.com/clima/test/builds/1#a"
SCONTROL = r"""#!/bin/bash
echo "scontrol $*" >> "$FAKE/log"
case "$1 $2" in
    "show node") printf '   Gres=gpu:A100:8\n   GresDrain=N/A\n   GresUsed=gpu:A100:1(IDX:%s)\n' "$(cat $FAKE/used)" ;;
    "show job") [ -e $FAKE/broken ] && exit 1
        printf '     Nodes=clima CPU_IDs=0 Mem=0 GRES=gpu:A100:1(IDX:%s)\n' "$(cat $FAKE/mine)" ;;
esac
[ "$1" != requeuehold ] || kill $PPID
[ "$1" != update ] || [ ! -e $FAKE/update_fails ]
"""
SQUEUE = r"""#!/bin/bash
echo "squeue $*" >> "$FAKE/log"
case "$*" in
    *PENDING*) cat $FAKE/pending ;;
    *RUNNING*) cat $FAKE/running ;;
    *) echo "%s" ;;
esac
""" % URL
AGENT = """#!/bin/bash
echo "agent $*" >> "$FAKE/log"
"""


class FakeSlurm(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        os.mkdir(os.path.join(self.dir, "bin"))
        for name, text in (("scontrol", SCONTROL), ("squeue", SQUEUE), ("buildkite-agent", AGENT)):
            path = self.write("bin/" + name, text)
            os.chmod(path, 0o755)
        shutil.copy(os.path.join(BIN, "excluded_gpus.py"), os.path.join(self.dir, "bin"))
        self.write(".buildkite_token", "unused")
        for name in ("log", "running", "pending"):
            self.write(name, "")
        env = {"FAKE": self.dir, "BUILDKITE_PATH": self.dir, "BUILDKITE_QUEUE": "clima",
               "BUILDKITE_EXCLUDE_GPUS": "1,7", "SLURM_JOB_ID": "5", "SLURMD_NODENAME": "clima",
               "PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"]}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def log(self):
        with open(os.path.join(self.dir, "log")) as f:
            return f.read()

    def gpus(self, mine, used):
        self.write("mine", mine)
        self.write("used", used)


class ScheduleJobTest(FakeSlurm):
    def schedule(self):
        return subprocess.run(["bash", os.path.join(BIN, "schedule_job.sh"), "job-uuid"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=30)

    def test_allowed_gpu_starts_agent(self):
        self.gpus("0", "0-7")
        self.schedule()
        self.assertIn("agent start", self.log())
        self.assertNotIn("error=", self.log())

    def test_no_exclusion_never_calls_slurm(self):
        with mock.patch.dict(os.environ, {"BUILDKITE_EXCLUDE_GPUS": ""}):
            self.schedule()
        self.assertIn("agent start", self.log())
        self.assertNotIn("scontrol", self.log())

    def test_excluded_gpu_is_kept_until_replacement_runs(self):
        self.gpus("7", "1-7")
        self.write("running", URL + "\n")
        self.assertEqual(self.schedule().returncode, 0)
        self.assertIn("scontrol update JobId=5 JobName=bk_gpu_hold", self.log())
        self.assertNotIn("requeuehold", self.log())
        self.assertNotIn("agent", self.log())

    def test_requeues_held_when_no_allowed_gpu_is_free(self):
        self.gpus("1", "0,1-6")  # only 7 is free, and it is excluded
        self.schedule()
        self.assertIn("scontrol requeuehold 5", self.log())
        self.assertNotIn("JobName", self.log())
        self.assertNotIn("agent", self.log())

    def test_failed_rename_does_not_start_agent(self):
        self.gpus("7", "1-7")
        self.write("update_fails", "")
        self.assertEqual(self.schedule().returncode, 0)
        self.assertIn("JobName", self.log())
        self.assertNotIn("agent", self.log())

    def test_multi_gpu_job_needs_enough_free_gpus(self):
        self.gpus("0-1", "0-6")
        self.schedule()
        self.assertIn("requeuehold", self.log())

    def test_job_that_never_fits_reports_an_error(self):
        self.gpus("0-7", "0-7")
        self.schedule()
        self.assertIn("error=Job needs more GPUs", self.log())

    def test_failed_check_starts_agent(self):
        self.write("broken", "")
        self.assertIn("Warning: GPU exclusion check failed", self.schedule().stdout)
        self.assertIn("agent start", self.log())


class HoldTest(FakeSlurm):
    def test_gives_up_when_no_replacement_starts(self):
        self.gpus("1", "1")
        with mock.patch.multiple(excluded_gpus, HOLD_SECONDS=0.2, CHECK_SECONDS=0.05):
            self.assertEqual(excluded_gpus.main(), excluded_gpus.EXIT_JOB)

    def test_parsing(self):
        self.assertEqual(excluded_gpus.parse_indices("0-2, 7"), {0, 1, 2, 7})
        self.assertEqual(excluded_gpus.parse_indices(""), set())
        self.assertEqual(excluded_gpus.gres_indices("GRES=gpu:A100:0(IDX:N/A)"), set())
        self.assertEqual(excluded_gpus.gres_indices("GRES=gpu:2(IDX:0,3)"), {0, 3})


class ReleaseTest(FakeSlurm):
    HELD = "".join("%d,job requeued in held state\n" % i for i in (11, 12, 13))

    def released(self, minute, used, pending=HELD):
        import job_schedulers
        self.write("used", used)
        self.write("pending", pending)
        with mock.patch.object(job_schedulers, "datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 1, 12, minute)
            job_schedulers.SlurmJobScheduler().release_held_jobs(logging.getLogger("test"))
        return [line.split()[-1] for line in self.log().splitlines() if "release" in line]

    def test_one_per_free_allowed_gpu_oldest_first(self):
        self.assertEqual(self.released(3, "2-6"), ["11"])  # 0 is free; 1 and 7 do not count

    def test_none_while_allowed_gpus_are_used(self):
        self.assertEqual(self.released(3, "0,2-6"), [])

    def test_all_on_the_timed_retry(self):
        self.assertEqual(self.released(20, "0-7"), ["11", "12", "13"])

    def test_leaves_other_pending_jobs_alone(self):
        self.assertEqual(self.released(20, "0", "11,JobHeldUser\n12,Priority\n"), [])

    def test_nothing_without_exclusions(self):
        with mock.patch.dict(os.environ, {"BUILDKITE_EXCLUDE_GPUS": ""}):
            self.assertEqual(self.released(20, "0"), [])


if __name__ == "__main__":
    unittest.main()
