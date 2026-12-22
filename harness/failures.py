"""Tells a transient network failure apart from a failed build.

A step that failed because a fetch hit a transient cause (HTTP 429 or 5xx, a timeout, a reset
or refused connection, a failed host lookup) is an infrastructure failure: redispatch it, it is
not a benchmark finding. A permanent fetch failure (404, a missing artifact) is a finding.

Only the failure itself is read: Bazel `ERROR:` blocks, Gradle's "What went wrong" blocks, and
otherwise the last lines of the failed step. Bazel's `Error downloading [urls]` states only the
last URL's error, so the `Download from <url> failed` warnings for exactly those URLs are read
too. Other warnings, such as fallback-URL 404s before a later URL succeeded, are not.
"""
import re

TRANSIENT = re.compile(
    r"(?:GET returned|status code|response code:?|returned error:|HTTP/[0-9.]+|HTTP error)\s*(?:429|5[0-9][0-9])\b"
    r"|\b429 Too Many Requests|\b50[0-4] (?:Internal Server Error|Bad Gateway|Service Unavailable|Gateway Time-?out)"
    r"|(?:connect|read|connection|operation) timed out|SocketTimeoutException|Connection reset"
    r"|Connection refused|Got socket error|SocketException|Network is unreachable"
    r"|UnknownHostException|Temporary failure in name resolution|Could not resolve host"
    r"|Remote host terminated the handshake|Connection closed before full header"
    r"|curl: \((?:5|6|7|28|35|52|55|56)\)",
    re.IGNORECASE)

# GitHub job logs prefix every line with an ISO timestamp; tools may colour their output.
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[0-9:.]+Z ")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BAZEL_MESSAGE = re.compile(r"^(?:INFO|WARNING|DEBUG|ERROR|FAILED):|^(?:Target |Loading|Analyzing|Computing)")
TAIL_LINES = 40
FAILED_DOWNLOAD = re.compile(r"Error downloading \[([^\]]*)\]")
URL_WARNING = re.compile(r"^WARNING: Download from (\S+) failed:")


def failure_region(output):
    """Returns the lines that state why a step failed."""
    lines = [ANSI.sub("", TIMESTAMP.sub("", line)) for line in output.splitlines()]
    region, in_bazel_error, in_gradle_error = [], False, False
    for line in lines:
        if line.startswith("ERROR:"):
            in_bazel_error = True
        elif in_bazel_error and BAZEL_MESSAGE.match(line):
            in_bazel_error = False
        if line.startswith("* What went wrong:"):
            in_gradle_error = True
        elif in_gradle_error and line.startswith("* Try:"):
            in_gradle_error = False
        if in_bazel_error or in_gradle_error:
            region.append(line)
    return region or lines[-TAIL_LINES:]


def transient_failure_lines(output, limit=20):
    """Returns the failure lines of `output` that name a transient network cause."""
    region = failure_region(output)
    lines = [line for line in region if TRANSIENT.search(line)]
    failed_urls = {url.strip() for line in region for urls in FAILED_DOWNLOAD.findall(line)
                   for url in urls.split(",")}
    if failed_urls:
        for line in output.splitlines():
            line = ANSI.sub("", TIMESTAMP.sub("", line))
            warning = URL_WARNING.match(line)
            if warning and warning.group(1) in failed_urls and TRANSIENT.search(line):
                lines.append(line)
    return [line.strip()[:500] for line in lines][:limit]


def failed_step_output(job_log):
    """Returns the output of the steps that failed in a GitHub job log."""
    sections, current, failed = [], [], False
    for line in job_log.splitlines():
        text = TIMESTAMP.sub("", line)
        if text.startswith("##[group]Run "):
            if failed:
                sections.append("\n".join(current))
            current, failed = [], False
        current.append(line)
        failed = failed or text.startswith("##[error]")
    if failed:
        sections.append("\n".join(current))
    return "\n".join(sections)
