"""Tells a failed network fetch apart from a failed build.

A row or job that fails on one of these lines is an infrastructure failure: redispatch it,
it is not a benchmark finding.
"""
import re

DOWNLOAD_FAILURE = re.compile(
    r"Error downloading|Download from \S+ failed|HTTP response code: 429|returned 429|"
    r"Could not (?:GET|HEAD|download|resolve host)|Could not resolve all (?:files|dependencies)|"
    r"Connection (?:reset|refused|timed out)|Read timed out|Failed to fetch|"
    r"Unable to download|Got socket error")


def download_failure_lines(output, limit=20):
    lines = [line.strip()[:500] for line in output.splitlines() if DOWNLOAD_FAILURE.search(line)]
    return lines[:limit]
