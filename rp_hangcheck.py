#!/usr/bin/env python3
"""
RenderPal hung-chunk detector and restarter.

Without arguments it discovers all currently rendering net jobs and analyzes
each of them. With a job ID it analyzes only that single job.

By DEFAULT it is a dry run - it only reports what it would do. Pass --arm to
actually restart the detected chunks. Several safety guards protect against
runaway behavior; see the configuration block.

Usage:
    python rp_hangcheck.py                 # all rendering jobs, dry run
    python rp_hangcheck.py 7149            # one job, dry run
    python rp_hangcheck.py --arm           # all rendering jobs, REAL restarts
    python rp_hangcheck.py 7149 --arm      # one job, REAL restarts
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import os
from datetime import datetime
from dataclasses import dataclass
from typing import Optional
from xml.etree import ElementTree


# --- Configuration (adjust to your environment) -----------------------------

RPRCCMD_PATH: str = r"C:\Program Files (x86)\RenderPal V2\CmdRC\RpRcCmd.exe"

# Leave empty to use the values from RpRcCmd.conf (recommended). Otherwise set
# explicitly, e.g. RP_SERVER = "192.168.0.100:1972" and RP_LOGIN = "user:password".
RP_SERVER: str = ""
RP_LOGIN: str = ""

# Only analyze a job once at least this many chunks are finished.
MIN_FINISHED_CHUNKS: int = 10

# A running chunk is considered hung if its elapsed time exceeds the longest
# finished chunk's time multiplied by this factor.
HANG_MULTIPLIER: float = 1.5

# Optional extra safety net: only flag a running chunk as hung if its average
# CPU usage is also at/below LOW_CPU_THRESHOLD.
# NOTE: a chunk stuck in an endless loop can still use full CPU, so enabling
# this would miss that kind of hang. The hangs you observed showed CPU ~0.0,
# so this is a safe extra filter for THAT pattern but not a catch-all.
REQUIRE_LOW_CPU: bool = False
LOW_CPU_THRESHOLD: float = 0.05

# Safety cap: never restart more than this many chunks in a single run.
# If more are detected, the run restarts only the cap and logs a warning,
# so a bad threshold can't restart the whole farm at once.
MAX_RESTARTS_PER_RUN: int = 20

# Give up on a chunk that has already been attempted this many times, to avoid
# restarting a genuinely broken frame over and over. 0 disables this guard.
MAX_ATTEMPTS_BEFORE_GIVEUP: int = 5

# Where to log every real restart (and skips/errors). Set to "" to disable.
# Defaults to a log file next to this script.
LOG_FILE: str = os.path.join(os.path.dirname(__file__), "rp_hangcheck.log")

# RenderPal status codes (shared by jobs and chunks).
STATUS_PENDING: int = 1
STATUS_RENDERING: int = 3
STATUS_DONE: int = 4
STATUS_ERRONEOUS: int = 6


# --- Data model -------------------------------------------------------------

@dataclass
class Job:
    jobId: int
    status: int
    statusText: str
    name: str
    chunkCountDone: int
    chunkCount: int


@dataclass
class Chunk:
    chunkId: int
    netJobId: int
    status: int
    statusText: str
    renderingTimeMs: int
    avgCpuUsage: float
    renderingClient: str
    frames: str
    attempts: int


# --- Server access ----------------------------------------------------------

def _baseCommand() -> list[str]:
    command: list[str] = [RPRCCMD_PATH]
    if RP_SERVER:
        command += ["-server", RP_SERVER]
    if RP_LOGIN:
        command += ["-login", RP_LOGIN]
    return command


def runQuery(queryString: str) -> str:
    """Run RpRcCmd with the given query string and return the raw XML."""
    tmpHandle, tmpPath = tempfile.mkstemp(suffix=".xml", prefix="rp_query_")
    os.close(tmpHandle)
    try:
        command = _baseCommand() + ["-query", queryString, tmpPath]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"RpRcCmd returned code {result.returncode}.\n"
                f"stdout: {result.stdout.strip()}\n"
                f"stderr: {result.stderr.strip()}"
            )
        with open(tmpPath, "r", encoding="utf-8") as xmlFile:
            return xmlFile.read()
    finally:
        if os.path.exists(tmpPath):
            os.remove(tmpPath)


def restartChunk(chunk: Chunk) -> tuple[bool, str]:
    """Send a real restart command for one chunk. Returns (success, message)."""
    token = f"restart:{chunk.chunkId}@{chunk.netJobId}"
    command = _baseCommand() + ["-control_chunk", token]
    result = subprocess.run(command, capture_output=True, text=True)
    success = result.returncode == 0
    message = result.stdout.strip() or result.stderr.strip()
    if not success and not message:
        message = f"return code {result.returncode}"
    return success, message


# --- XML helpers ------------------------------------------------------------

def _intOf(node: ElementTree.Element, tag: str, default: int = 0) -> int:
    child = node.find(tag)
    if child is None or child.text is None or child.text.strip() == "":
        return default
    try:
        return int(child.text.strip())
    except ValueError:
        return default


def _floatOf(node: ElementTree.Element, tag: str, default: float = 0.0) -> float:
    child = node.find(tag)
    if child is None or child.text is None or child.text.strip() == "":
        return default
    try:
        return float(child.text.strip())
    except ValueError:
        return default


def _textOf(node: ElementTree.Element, tag: str, default: str = "") -> str:
    child = node.find(tag)
    if child is None or child.text is None:
        return default
    return child.text.strip()


def parseJobs(xmlText: str) -> list[Job]:
    """Parse the net job XML (netjob:* query) into a list of Job objects."""
    root = ElementTree.fromstring(xmlText)
    jobs: list[Job] = []
    for node in root.findall("NetJob"):
        jobs.append(
            Job(
                jobId=_intOf(node, "NetJobID"),
                status=_intOf(node, "Status"),
                statusText=_textOf(node, "StatusText"),
                name=_textOf(node, "Name"),
                chunkCountDone=_intOf(node, "ChunkCountDone"),
                chunkCount=_intOf(node, "ChunkCount"),
            )
        )
    return jobs


def parseChunks(xmlText: str) -> list[Chunk]:
    """Parse the chunk XML (chunks:* query) into a list of Chunk objects."""
    root = ElementTree.fromstring(xmlText)
    chunks: list[Chunk] = []
    for node in root.findall("NetJobChunk"):
        chunks.append(
            Chunk(
                chunkId=_intOf(node, "ChunkID"),
                netJobId=_intOf(node, "NetJobID"),
                status=_intOf(node, "Status"),
                statusText=_textOf(node, "StatusText"),
                renderingTimeMs=_intOf(node, "RenderingTime"),
                avgCpuUsage=_floatOf(node, "AvgCPUUsage"),
                renderingClient=_textOf(node, "RenderingClient"),
                frames=_textOf(node, "Frames"),
                attempts=_intOf(node, "Attempts"),
            )
        )
    return chunks


def groupChunksByJob(chunks: list[Chunk]) -> dict[int, list[Chunk]]:
    grouped: dict[int, list[Chunk]] = {}
    for chunk in chunks:
        grouped.setdefault(chunk.netJobId, []).append(chunk)
    return grouped


# --- Core logic -------------------------------------------------------------

def findHungChunks(chunks: list[Chunk]) -> tuple[list[Chunk], Optional[int]]:
    """
    Apply the detection rule to one job's chunks.

    Returns the list of hung chunks and the timing threshold (in ms) used.
    The threshold is None when the minimum-finished gate is not met.
    """
    finished = [c for c in chunks if c.status == STATUS_DONE]
    running = [c for c in chunks if c.status == STATUS_RENDERING]

    if len(finished) < MIN_FINISHED_CHUNKS:
        return [], None

    longestFinishedMs = max(c.renderingTimeMs for c in finished)
    thresholdMs = int(longestFinishedMs * HANG_MULTIPLIER)

    hung: list[Chunk] = []
    for chunk in running:
        if chunk.renderingTimeMs <= thresholdMs:
            continue
        if REQUIRE_LOW_CPU and chunk.avgCpuUsage > LOW_CPU_THRESHOLD:
            continue
        hung.append(chunk)

    return hung, thresholdMs


# --- Logging ----------------------------------------------------------------

def writeLog(line: str) -> None:
    timestamped = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {line}"
    print(timestamped)
    if not LOG_FILE:
        return
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as logFile:
            logFile.write(timestamped + "\n")
    except OSError as error:
        print(f"  (could not write log file: {error})", file=sys.stderr)


# --- Output helpers ---------------------------------------------------------

def msToHuman(milliseconds: int) -> str:
    totalSeconds = milliseconds // 1000
    minutes = totalSeconds // 60
    seconds = totalSeconds % 60
    return f"{minutes} min {seconds} sec"


def reportJob(job: Job, chunks: list[Chunk]) -> list[Chunk]:
    """Print the analysis for one job and return its hung chunks."""
    finished = [c for c in chunks if c.status == STATUS_DONE]
    running = [c for c in chunks if c.status == STATUS_RENDERING]

    hung, thresholdMs = findHungChunks(chunks)

    print(f"\nJob {job.jobId} ({job.name})")
    print(f"  {len(chunks)} chunks: {len(finished)} done, "
          f"{len(running)} rendering")

    if thresholdMs is None:
        print(f"  Only {len(finished)} finished - gate is "
              f"{MIN_FINISHED_CHUNKS}. Skipped.")
        return []

    longestFinishedMs = max(c.renderingTimeMs for c in finished)
    print(f"  Longest finished: {msToHuman(longestFinishedMs)}  |  "
          f"threshold x{HANG_MULTIPLIER}: {msToHuman(thresholdMs)}")

    if not hung:
        print("  No hung chunks.")
        return []

    print(f"  Detected {len(hung)} hung chunk(s):")
    for chunk in hung:
        client = chunk.renderingClient or "?"
        print(f"    - Chunk {chunk.chunkId} (frames {chunk.frames}) "
              f"on {client}: running {msToHuman(chunk.renderingTimeMs)}, "
              f"CPU {chunk.avgCpuUsage:.2f}, attempts {chunk.attempts}")
    return hung


def printRestartCommands(hung: list[Chunk]) -> None:
    if not hung:
        return
    print("\nRestart commands (dry run, not executed):")
    for chunk in hung:
        print(f'  RpRcCmd.exe -control_chunk '
              f'"restart:{chunk.chunkId}@{chunk.netJobId}"')


# --- Arming -----------------------------------------------------------------

def executeRestarts(hung: list[Chunk]) -> None:
    """Actually restart the hung chunks, honoring all safety guards."""
    if not hung:
        return

    # Guard: skip chunks that already exhausted their attempts.
    if MAX_ATTEMPTS_BEFORE_GIVEUP > 0:
        eligible = []
        for chunk in hung:
            if chunk.attempts >= MAX_ATTEMPTS_BEFORE_GIVEUP:
                writeLog(
                    f"SKIP chunk {chunk.chunkId}@{chunk.netJobId}: "
                    f"{chunk.attempts} attempts >= "
                    f"{MAX_ATTEMPTS_BEFORE_GIVEUP}, giving up."
                )
            else:
                eligible.append(chunk)
    else:
        eligible = list(hung)

    # Guard: cap the number of restarts per run.
    if len(eligible) > MAX_RESTARTS_PER_RUN:
        writeLog(
            f"WARNING: {len(eligible)} chunks eligible but cap is "
            f"{MAX_RESTARTS_PER_RUN}. Restarting only the first "
            f"{MAX_RESTARTS_PER_RUN}."
        )
        eligible = eligible[:MAX_RESTARTS_PER_RUN]

    for chunk in eligible:
        success, message = restartChunk(chunk)
        status = "OK" if success else "FAILED"
        writeLog(
            f"RESTART {status} chunk {chunk.chunkId}@{chunk.netJobId} "
            f"(ran {msToHuman(chunk.renderingTimeMs)}, "
            f"attempt {chunk.attempts}) -> {message}"
        )


# --- Orchestration ----------------------------------------------------------

def analyzeJobs(jobs: list[Job]) -> list[Chunk]:
    """Query chunks for the given jobs, analyze each, return all hung chunks."""
    candidates = [j for j in jobs if j.chunkCountDone >= MIN_FINISHED_CHUNKS]
    skipped = [j for j in jobs if j.chunkCountDone < MIN_FINISHED_CHUNKS]

    for job in skipped:
        print(f"\nJob {job.jobId} ({job.name})")
        print(f"  {job.chunkCountDone} done < {MIN_FINISHED_CHUNKS}. "
              f"Skipped (no chunk query needed).")

    if not candidates:
        return []

    jobIds = ",".join(str(j.jobId) for j in candidates)
    chunksXml = runQuery(f"chunks:{jobIds}")
    chunksByJob = groupChunksByJob(parseChunks(chunksXml))

    allHung: list[Chunk] = []
    for job in candidates:
        jobChunks = chunksByJob.get(job.jobId, [])
        allHung += reportJob(job, jobChunks)
    return allHung


def finish(allHung: list[Chunk], armed: bool) -> None:
    print(f"\n=== Total hung chunks detected: {len(allHung)} ===")
    if armed:
        if allHung:
            print("ARMED - restarting now:")
        executeRestarts(allHung)
    else:
        printRestartCommands(allHung)
        if allHung:
            print("\n(Dry run. Pass --arm to actually restart these.)")


def runAllRenderingJobs(armed: bool) -> None:
    jobs = parseJobs(runQuery("netjob:*"))
    rendering = [j for j in jobs if j.status == STATUS_RENDERING]
    print(f"Found {len(jobs)} job(s) total, {len(rendering)} rendering.")
    if not rendering:
        return
    finish(analyzeJobs(rendering), armed)


def runSingleJob(jobId: int, armed: bool) -> None:
    jobs = parseJobs(runQuery(f"netjob:{jobId}"))
    if not jobs:
        print(f"Job {jobId} not found.")
        return
    finish(analyzeJobs(jobs), armed)


# --- Entry point ------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Detect and optionally restart hung RenderPal chunks."
    )
    parser.add_argument(
        "jobId",
        type=int,
        nargs="?",
        default=None,
        help="Optional net job ID. If omitted, all rendering jobs are checked.",
    )
    parser.add_argument(
        "--arm",
        action="store_true",
        help="Actually restart detected chunks. Without it, this is a dry run.",
    )
    args = parser.parse_args()

    try:
        if args.jobId is None:
            runAllRenderingJobs(args.arm)
        else:
            runSingleJob(args.jobId, args.arm)
    except (RuntimeError, FileNotFoundError) as error:
        print(f"Query failed: {error}", file=sys.stderr)
        sys.exit(1)
    except ElementTree.ParseError as error:
        print(f"Could not parse XML: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()