"""Bounded Win32 Job Object primitive check on a disposable Windows runner."""

import argparse
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


MIB = 1024 * 1024
JOB_MEMORY = 80 * MIB
READY_DEADLINE = 5.0
CPU_BURN_DEADLINE = 4.5


class BasicLimits(C.Structure):
    _fields_ = [
        ("per_process_user_time", C.c_int64), ("per_job_user_time", C.c_int64),
        ("flags", W.DWORD), ("minimum_working_set", C.c_size_t), ("maximum_working_set", C.c_size_t),
        ("active_process_limit", W.DWORD), ("affinity", C.c_size_t),
        ("priority_class", W.DWORD), ("scheduling_class", W.DWORD),
    ]


class ExtendedLimits(C.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io_counters", C.c_uint64 * 6),
        ("process_memory", C.c_size_t), ("job_memory", C.c_size_t),
        ("peak_process_memory", C.c_size_t), ("peak_job_memory", C.c_size_t),
    ]


class CpuRate(C.Structure):
    _fields_ = [("flags", W.DWORD), ("rate", W.DWORD)]


class Accounting(C.Structure):
    _fields_ = [
        ("user_time", C.c_int64), ("kernel_time", C.c_int64),
        ("period_user_time", C.c_int64), ("period_kernel_time", C.c_int64),
        ("page_faults", W.DWORD), ("total_processes", W.DWORD),
        ("active_processes", W.DWORD), ("terminated_processes", W.DWORD),
    ]


class Pids(C.Structure):
    _fields_ = [("assigned", W.DWORD), ("count", W.DWORD), ("pids", C.c_size_t * 16)]


class StartupInfo(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("reserved", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR),
        ("x", W.DWORD), ("y", W.DWORD), ("width", W.DWORD), ("height", W.DWORD),
        ("columns", W.DWORD), ("rows", W.DWORD), ("fill", W.DWORD), ("flags", W.DWORD),
        ("show", W.WORD), ("reserved_size", W.WORD), ("reserved_bytes", C.c_void_p),
        ("stdin", W.HANDLE), ("stdout", W.HANDLE), ("stderr", W.HANDLE),
    ]


class ProcessInfo(C.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD)]


def win32():
    kernel = C.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": (W.HANDLE, C.c_void_p, W.LPCWSTR),
        "SetInformationJobObject": (W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD),
        "QueryInformationJobObject": (W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p),
        "CreateProcessW": (W.BOOL, W.LPCWSTR, W.LPWSTR, C.c_void_p, C.c_void_p, W.BOOL,
                           W.DWORD, C.c_void_p, W.LPCWSTR, C.POINTER(StartupInfo), C.POINTER(ProcessInfo)),
        "AssignProcessToJobObject": (W.BOOL, W.HANDLE, W.HANDLE),
        "IsProcessInJob": (W.BOOL, W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)),
        "ResumeThread": (W.DWORD, W.HANDLE),
        "OpenProcess": (W.HANDLE, W.DWORD, W.BOOL, W.DWORD),
        "WaitForSingleObject": (W.DWORD, W.HANDLE, W.DWORD),
        "GetExitCodeProcess": (W.BOOL, W.HANDLE, C.POINTER(W.DWORD)),
        "TerminateProcess": (W.BOOL, W.HANDLE, W.UINT),
        "TerminateJobObject": (W.BOOL, W.HANDLE, W.UINT),
        "CloseHandle": (W.BOOL, W.HANDLE),
        "VirtualAlloc": (C.c_void_p, C.c_void_p, C.c_size_t, W.DWORD, W.DWORD),
        "VirtualFree": (W.BOOL, C.c_void_p, C.c_size_t, W.DWORD),
    }
    for name, (result, *args) in signatures.items():
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, args
    return kernel


def checked(value, operation):
    if not value:
        raise OSError(C.get_last_error(), operation)
    return value


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def set_job(kernel, job, info_class, data):
    checked(kernel.SetInformationJobObject(job, info_class, C.byref(data), C.sizeof(data)),
            f"SetInformationJobObject class {info_class}")


def query_job(kernel, job, info_class, structure):
    data = structure()
    checked(kernel.QueryInformationJobObject(job, info_class, C.byref(data), C.sizeof(data), None),
            f"QueryInformationJobObject class {info_class}")
    return data


def set_cpu_cap(kernel, job, cpu_rate):
    expected = CpuRate(0x1 | 0x4, cpu_rate)  # ENABLE | HARD_CAP
    set_job(kernel, job, 15, expected)
    observed = query_job(kernel, job, 15, CpuRate)
    require((observed.flags, observed.rate) == (expected.flags, expected.rate),
            "job hard CPU cap failed readback")


@contextmanager
def create_job(kernel, memory_limit=0, active_limit=0):
    job = checked(kernel.CreateJobObjectW(None, None), "CreateJobObjectW")
    try:
        limits = ExtendedLimits()
        # KILL_ON_JOB_CLOSE. Do not enable breakaway or handle inheritance.
        limits.basic.flags = 0x2000
        if memory_limit:
            limits.basic.flags |= 0x200  # JOB_MEMORY
            limits.job_memory = memory_limit
        if active_limit:
            limits.basic.flags |= 0x8  # ACTIVE_PROCESS
            limits.basic.active_process_limit = active_limit
        set_job(kernel, job, 9, limits)
        observed = query_job(kernel, job, 9, ExtendedLimits)
        require(observed.basic.flags == limits.basic.flags and observed.job_memory == memory_limit
                and observed.basic.active_process_limit == active_limit,
                "job memory, process count or lifetime flags failed readback")
        yield job
    finally:
        kernel.CloseHandle(job)


def fixture_args(directory, mode, label=None):
    executable = str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())
    command = [executable, "-I", "-B", str(Path(__file__).resolve()), "--fixture", mode,
               "--directory", str(directory)]
    if label is not None:
        command.extend(["--label", str(label)])
    return command


def member(kernel, process, job):
    result = W.BOOL()
    checked(kernel.IsProcessInJob(process, job, C.byref(result)), "IsProcessInJob")
    return bool(result.value)


@contextmanager
def create_inside(kernel, job, directory, mode):
    startup = StartupInfo()
    startup.size = C.sizeof(startup)
    process = ProcessInfo()
    command = fixture_args(directory, mode)
    argv = C.create_unicode_buffer(subprocess.list2cmdline(command))
    # CREATE_SUSPENDED | CREATE_NO_WINDOW. Associate before any fixture code can run.
    checked(kernel.CreateProcessW(command[0], argv, None, None, False,
                                  0x4 | 0x08000000, None, str(directory),
                                  C.byref(startup), C.byref(process)), "CreateProcessW")
    try:
        checked(kernel.AssignProcessToJobObject(job, process.process), "AssignProcessToJobObject")
        require(member(kernel, process.process, job), "job membership was not applied")
        require(kernel.ResumeThread(process.thread) == 1, "fixture did not resume from suspended state")
        yield process
    finally:
        if kernel.WaitForSingleObject(process.process, 0) != 0:
            kernel.TerminateProcess(process.process, 17)
            kernel.WaitForSingleObject(process.process, 1500)
        kernel.CloseHandle(process.thread)
        kernel.CloseHandle(process.process)


def wait_until(predicate, deadline, failure):
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.03)
    raise TimeoutError(failure)


def read_members(kernel, job):
    view = query_job(kernel, job, 3, Pids)
    require(view.count <= len(view.pids) and view.assigned == view.count, "job process list was truncated")
    return list(view.pids[:view.count])


def exit_code(kernel, handle):
    status = W.DWORD()
    checked(kernel.GetExitCodeProcess(handle, C.byref(status)), "GetExitCodeProcess")
    return status.value


def worker_markers(directory, state):
    return [(directory / f"cpu-{state}-{label}").is_file() for label in range(2)]


def ready_workers(directory):
    pids = set()
    for label in range(2):
        path = directory / f"cpu-ready-{label}"
        try:
            value = path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return set()
        if not value.isdecimal():
            return set()
        pids.add(int(value))
    return pids


def cpu_observation(kernel, job, root, directory):
    accounting = query_job(kernel, job, 1, Accounting)
    exits = []
    for label in range(2):
        path = directory / f"cpu-exit-{label}"
        # These files contain only a locally owned subprocess exit code.
        exits.append(int(path.read_text()) if path.is_file() else None)
    return {"active_processes": accounting.active_processes,
            "total_processes": accounting.total_processes,
            "terminated_processes": accounting.terminated_processes,
            "listed_members": len(read_members(kernel, job)),
            "workers_spawned": worker_markers(directory, "spawned"),
            "workers_ready": worker_markers(directory, "ready"),
            "workers_burning": worker_markers(directory, "burning"),
            "worker_exits": exits, "root_exit_code": exit_code(kernel, root.process)}


def terminate_and_wait(kernel, job, pids):
    handles = []
    try:
        for pid in pids:
            handle = checked(kernel.OpenProcess(0x00100000 | 0x1000, False, pid), "OpenProcess")
            handles.append(handle)
            require(member(kernel, handle, job), "owned process identity changed before termination")
        checked(kernel.TerminateJobObject(job, 17), "TerminateJobObject")
        finish = time.monotonic() + 1.5
        for handle in handles:
            timeout_ms = max(0, int((finish - time.monotonic()) * 1000))
            require(kernel.WaitForSingleObject(handle, timeout_ms) == 0,
                    "owned descendant did not terminate")
        wait_until(lambda: not read_members(kernel, job), finish, "terminated job was not empty")
        return len(handles)
    finally:
        for handle in handles:
            kernel.CloseHandle(handle)


def cpu_fixture(kernel, directory, report):
    logical = os.cpu_count() or 1
    hard_cap = min(1000, max(1, 4500 // logical))
    estimated_cores = logical * hard_cap / 10000
    report.update(stage="cold_start", hard_cap_basis_points=hard_cap, logical_processors=logical,
                  active_process_limit=8)
    # Separate CPU and memory experiments. Interpreter startup is not the CPU
    # test workload, and three Python runtimes do not share the memory test cap.
    with create_job(kernel, active_limit=8) as job, create_inside(kernel, job, directory, "parent") as root:
        try:
            def running_members():
                pids = read_members(kernel, job)
                workers = ready_workers(directory)
                if len(workers) == 2 and root.pid not in workers and workers | {root.pid} <= set(pids):
                    return pids
                return None

            pids = wait_until(running_members, time.monotonic() + READY_DEADLINE,
                              "two idle descendants did not become ready")
            require(root.pid in pids, "root is missing from job member list")
            workers = ready_workers(directory)
            report["verified_worker_members"] = len(workers)
            report["member_count_before_burn"] = len(pids)
            report["stage"] = "heartbeat_start"
            with subprocess.Popen(fixture_args(directory, "heartbeat"), creationflags=0x08000000) as heartbeat:
                require(not member(kernel, int(heartbeat._handle), job), "heartbeat accidentally shared the quota")
                tick_file = directory / "heartbeat"
                wait_until(tick_file.is_file, time.monotonic() + 2.0, "independent heartbeat did not start")
                old_tick = tick_file.stat().st_size
                report["stage"] = "cpu_cap"
                set_cpu_cap(kernel, job, hard_cap)
                report["cpu_cap_read_back"] = True
                report["stage"] = "cpu_sample"
                previous = query_job(kernel, job, 1, Accounting)
                started = time.monotonic()
                (directory / "cpu-go").touch()
                time.sleep(3.0)
                final = query_job(kernel, job, 1, Accounting)
                elapsed = time.monotonic() - started
                cpu = (final.user_time + final.kernel_time - previous.user_time - previous.kernel_time) / 10_000_000
                ticks = tick_file.stat().st_size - old_tick
                report.update(sample_seconds=round(elapsed, 3), job_cpu_seconds=round(cpu, 3),
                              heartbeat_ticks=ticks)
                current_members = read_members(kernel, job)
                require(workers | {root.pid} <= set(current_members)
                        and all(worker_markers(directory, "burning")),
                        "fixture exited before CPU accounting sample")
                require(0.10 < cpu <= elapsed * estimated_cores + 0.45, "observed CPU outside hard cap tolerance")
                require(ticks >= 10, "independent heartbeat stopped while the job was busy")
                report["stage"] = "terminate_owned_job"
                report["owned_members_terminated"] = terminate_and_wait(kernel, job, current_members)
                require(heartbeat.poll() is None, "independent heartbeat ended while closing job")
                report.update(stage="complete", independent_heartbeat_progressed=True,
                              remaining_members=len(read_members(kernel, job)))
                heartbeat.terminate()
                heartbeat.wait(timeout=1.5)
        except Exception:
            try:
                report["observation_at_failure"] = cpu_observation(kernel, job, root, directory)
            except (OSError, ValueError, RuntimeError) as error:
                report["observation_error_type"] = type(error).__name__
            raise


def memory_fixture(kernel, directory):
    with create_job(kernel, memory_limit=JOB_MEMORY) as job, create_inside(kernel, job, directory, "memory") as process:
        require(kernel.WaitForSingleObject(process.process, 4500) == 0, "memory fixture timed out")
        require(exit_code(kernel, process.process) == 0, "memory fixture returned an unexpected result")
        report = json.loads((directory / "memory.json").read_bytes())
        require(report["small_commit_succeeded"] and report["over_limit_commit_rejected"] and report["system_error"],
                "commit limit did not produce an explicit allocation error")
        report["job_committed_memory_limit_bytes"] = JOB_MEMORY
        return report


def run_fixture(mode, directory, label):
    if mode == "memory":
        kernel = win32()
        small = kernel.VirtualAlloc(None, 8 * MIB, 0x3000, 0x4)  # RESERVE | COMMIT, READWRITE
        require(small, "small bounded commit was unavailable")
        try:
            # Forced denial above the job cap. The fixture never touches these pages.
            large = kernel.VirtualAlloc(None, JOB_MEMORY + MIB, 0x3000, 0x4)
            error = C.get_last_error() if not large else 0
            if large:
                kernel.VirtualFree(large, 0, 0x8000)
            report = {"small_commit_succeeded": True, "over_limit_commit_rejected": not large,
                      "system_error": error}
            (directory / "memory.json").write_text(json.dumps(report), encoding="utf-8")
        finally:
            checked(kernel.VirtualFree(small, 0, 0x8000), "VirtualFree")
    elif mode == "heartbeat":
        end = time.monotonic() + CPU_BURN_DEADLINE + 1.0
        with (directory / "heartbeat").open("wb", buffering=0) as file:
            while time.monotonic() < end:
                file.write(b".")
                time.sleep(0.08)
    elif mode == "cpu":
        require(label is not None, "CPU fixture label is missing")
        (directory / f"cpu-ready-{label}").write_text(str(os.getpid()), encoding="ascii")
        signal = directory / "cpu-go"
        wait_until(signal.is_file, time.monotonic() + READY_DEADLINE + 2.5,
                   "CPU fixture did not receive its start signal")
        (directory / f"cpu-burning-{label}").touch()
        end = time.monotonic() + CPU_BURN_DEADLINE
        value = 0
        while time.monotonic() < end:
            value = (value * 134775813 + 1) & 0xFFFFFFFF
    else:
        workers = []
        try:
            for worker in range(2):
                workers.append(subprocess.Popen(fixture_args(directory, "cpu", worker), creationflags=0x08000000))
                (directory / f"cpu-spawned-{worker}").touch()
            end = time.monotonic() + READY_DEADLINE + 2.5 + CPU_BURN_DEADLINE
            pending = dict(enumerate(workers))
            while pending and time.monotonic() < end:
                for label, worker in tuple(pending.items()):
                    code = worker.poll()
                    if code is not None:
                        (directory / f"cpu-exit-{label}").write_text(str(code), encoding="ascii")
                        del pending[label]
                if pending:
                    time.sleep(0.05)
            require(not pending, "owned CPU worker reached its parent watchdog")
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=1.0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fixture", choices=("parent", "cpu", "heartbeat", "memory"))
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--label", type=int, choices=(0, 1))
    args = parser.parse_args()
    require(os.name == "nt", "Win32 resource probe requires Windows")
    if args.fixture:
        require(args.directory is not None and args.directory.is_dir(), "owned fixture directory is missing")
        run_fixture(args.fixture, args.directory, args.label)
        return
    require(args.output is not None and not args.output.exists(), "specify a fresh --output path")
    report = {"scope": "Win32 job primitives only, isolated synthetic fixtures", "status": "failed"}
    stage = "memory"
    try:
        with tempfile.TemporaryDirectory(prefix="cds-win-job-probe-") as temporary:
            directory = Path(temporary)
            kernel = win32()
            report["memory"] = memory_fixture(kernel, directory)
            stage = "cpu"
            cpu_fixture(kernel, directory, report.setdefault("cpu", {}))
        report["status"] = "passed"
    except Exception as error:
        report["error"] = {"stage": stage, "type": type(error).__name__,
                           "system_error": getattr(error, "errno", None)}
        raise
    finally:
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
