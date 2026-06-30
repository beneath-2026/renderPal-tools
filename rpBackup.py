#!/usr/bin/env python3
"""
RenderPal full data backup.

Dumps everything the RenderPal server currently knows into a dated folder
under BACKUP_ROOT, so the data survives deleting jobs from the server. It
writes the raw XML (full fidelity) plus flattened CSV files (jobs and chunks)
for easy statistics later.

Output layout (example):
    N:\\tmp\\rp_bkp\\2026-06-10\\
        jobs.xml              raw net job dump (netjob:*)
        chunks\\chunks_001.xml ... raw chunk dumps, batched
        clients.xml           raw client dump (best effort)
        pools.xml             raw pool+clients dump (best effort)
        statistics.xml        raw server statistics (best effort)
        jobs.csv              one row per job
        chunks.csv            one row per chunk
        backup_report.txt     what succeeded / failed

Usage:
    python rp_backup.py
"""

from __future__ import annotations

import csv
import subprocess
import os
from datetime import datetime, timedelta
from xml.etree import ElementTree


# --- Configuration ----------------------------------------------------------

RPRCCMD_PATH: str = r"C:\Program Files (x86)\RenderPal V2\CmdRC\RpRcCmd.exe"

# Leave empty to use the values from RpRcCmd.conf (recommended), or set them
# explicitly, e.g. RP_SERVER = "192.168.0.100:1972" and RP_LOGIN = "user:password".
RP_SERVER: str = ""
RP_LOGIN: str = ""

# Where dated backup folders are written.
BACKUP_ROOT: str = r"C:\renderpal_backups"

# How many job IDs to request per chunk query (keeps the command line short).
BATCH_SIZE: int = 100

# RenderPal serial dates count days since this epoch.
RP_EPOCH: datetime = datetime(1899, 12, 30)


# --- Server access ----------------------------------------------------------

def _baseCommand() -> list[str]:
    command: list[str] = [RPRCCMD_PATH]
    if RP_SERVER:
        command += ["-server", RP_SERVER]
    if RP_LOGIN:
        command += ["-login", RP_LOGIN]
    return command


def dumpQuery(queryString: str, outPath: str) -> bool:
    """Run a query and let RpRcCmd write the XML straight to outPath."""
    command = _baseCommand() + ["-query", queryString, outPath]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        message = result.stdout.strip() or result.stderr.strip()
        print(f"  FAILED ({queryString}): {message or result.returncode}")
        return False
    return True


# --- Helpers ----------------------------------------------------------------

def makeOutputDir() -> str:
    dateName = datetime.now().strftime("%Y-%m-%d")
    outDir = os.path.join(BACKUP_ROOT, dateName)
    os.makedirs(os.path.join(outDir, "chunks"), exist_ok=True)
    return outDir


def serialToIso(serial: float) -> str:
    """Convert a RenderPal serial date (days since 1899-12-30) to ISO text."""
    if serial <= 0:
        return ""
    return (RP_EPOCH + timedelta(days=serial)).strftime("%Y-%m-%d %H:%M:%S")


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


def extractJobIds(jobsXmlPath: str) -> list[int]:
    root = ElementTree.parse(jobsXmlPath).getroot()
    return [_intOf(node, "NetJobID") for node in root.findall("NetJob")]


# --- Backup steps -----------------------------------------------------------

def backupJobs(outDir: str) -> str:
    jobsPath = os.path.join(outDir, "jobs.xml")
    print("Dumping net jobs (netjob:*) ...")
    dumpQuery("netjob:*", jobsPath)
    return jobsPath


def backupChunks(outDir: str, jobIds: list[int]) -> list[str]:
    chunkPaths: list[str] = []
    batches = [jobIds[i:i + BATCH_SIZE] for i in range(0, len(jobIds), BATCH_SIZE)]
    print(f"Dumping chunks for {len(jobIds)} job(s) in {len(batches)} batch(es) ...")
    for index, batch in enumerate(batches, start=1):
        outPath = os.path.join(outDir, "chunks", f"chunks_{index:03d}.xml")
        idList = ",".join(str(jobId) for jobId in batch)
        if dumpQuery(f"chunks:{idList}", outPath):
            chunkPaths.append(outPath)
    return chunkPaths


def backupExtras(outDir: str) -> dict[str, bool]:
    """Best-effort dumps that may or may not be supported on every setup."""
    extras = {
        "clients.xml": "client:*",
        "pools.xml": "pool-clients:*",
        "statistics.xml": "statistics:*",
    }
    results: dict[str, bool] = {}
    for fileName, queryString in extras.items():
        print(f"Dumping {queryString} ...")
        results[fileName] = dumpQuery(queryString, os.path.join(outDir, fileName))
    return results


# --- CSV building -----------------------------------------------------------

JOB_CSV_FIELDS: list[str] = [
    "jobId", "name", "status", "statusText", "renderer",
    "chunkCount", "chunkCountDone", "timeElapsedMs", "totalCpuTimeMs",
    "priority", "paused", "urgent", "submitter", "project",
    "creationText", "finishText", "creationIso", "finishIso",
]


def buildJobsCsv(jobsXmlPath: str, outDir: str) -> int:
    root = ElementTree.parse(jobsXmlPath).getroot()
    rows: list[dict[str, object]] = []
    for node in root.findall("NetJob"):
        rows.append({
            "jobId": _intOf(node, "NetJobID"),
            "name": _textOf(node, "Name"),
            "status": _intOf(node, "Status"),
            "statusText": _textOf(node, "StatusText"),
            "renderer": _textOf(node, "Renderer"),
            "chunkCount": _intOf(node, "ChunkCount"),
            "chunkCountDone": _intOf(node, "ChunkCountDone"),
            "timeElapsedMs": _intOf(node, "TimeElapsed"),
            "totalCpuTimeMs": _intOf(node, "TotalCPUTime"),
            "priority": _intOf(node, "Priority"),
            "paused": _textOf(node, "Paused"),
            "urgent": _textOf(node, "Urgent"),
            "submitter": _textOf(node, "SubmitterName"),
            "project": _textOf(node, "Project"),
            "creationText": _textOf(node, "CreationDateText"),
            "finishText": _textOf(node, "FinishDateText"),
            "creationIso": serialToIso(_floatOf(node, "CreationDate")),
            "finishIso": serialToIso(_floatOf(node, "FinishDate")),
        })

    csvPath = os.path.join(outDir, "jobs.csv")
    with open(csvPath, "w", newline="", encoding="utf-8") as csvFile:
        writer = csv.DictWriter(csvFile, fieldnames=JOB_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


CHUNK_CSV_FIELDS: list[str] = [
    "jobId", "chunkId", "status", "statusText", "frames",
    "renderingClient", "renderingTimeMs", "avgCpuUsage",
    "attempts", "errorCount", "startText", "startIso",
]


def buildChunksCsv(chunkPaths: list[str], outDir: str) -> int:
    rows: list[dict[str, object]] = []
    for path in chunkPaths:
        root = ElementTree.parse(path).getroot()
        for node in root.findall("NetJobChunk"):
            rows.append({
                "jobId": _intOf(node, "NetJobID"),
                "chunkId": _intOf(node, "ChunkID"),
                "status": _intOf(node, "Status"),
                "statusText": _textOf(node, "StatusText"),
                "frames": _textOf(node, "Frames"),
                "renderingClient": _textOf(node, "RenderingClient"),
                "renderingTimeMs": _intOf(node, "RenderingTime"),
                "avgCpuUsage": _floatOf(node, "AvgCPUUsage"),
                "attempts": _intOf(node, "Attempts"),
                "errorCount": _intOf(node, "ErrorCount"),
                "startText": _textOf(node, "StartDateText"),
                "startIso": serialToIso(_floatOf(node, "StartDateTime")),
            })

    csvPath = os.path.join(outDir, "chunks.csv")
    with open(csvPath, "w", newline="", encoding="utf-8") as csvFile:
        writer = csv.DictWriter(csvFile, fieldnames=CHUNK_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# --- Orchestration ----------------------------------------------------------

def main() -> None:
    outDir = makeOutputDir()
    print(f"Backup folder: {outDir}\n")
    reportLines: list[str] = [f"RenderPal backup {datetime.now():%Y-%m-%d %H:%M:%S}"]

    jobsPath = backupJobs(outDir)
    jobIds = extractJobIds(jobsPath)
    reportLines.append(f"Jobs dumped: {len(jobIds)}")

    chunkPaths = backupChunks(outDir, jobIds)
    reportLines.append(f"Chunk batch files: {len(chunkPaths)}")

    extraResults = backupExtras(outDir)
    for fileName, ok in extraResults.items():
        reportLines.append(f"{fileName}: {'ok' if ok else 'FAILED/unsupported'}")

    print("\nBuilding CSVs ...")
    jobCount = buildJobsCsv(jobsPath, outDir)
    chunkCount = buildChunksCsv(chunkPaths, outDir)
    reportLines.append(f"jobs.csv rows: {jobCount}")
    reportLines.append(f"chunks.csv rows: {chunkCount}")

    reportPath = os.path.join(outDir, "backup_report.txt")
    with open(reportPath, "w", encoding="utf-8") as reportFile:
        reportFile.write("\n".join(reportLines) + "\n")

    print("\n--- Summary ---")
    print("\n".join(reportLines))
    print(f"\nDone. Everything is in {outDir}")


if __name__ == "__main__":
    main()