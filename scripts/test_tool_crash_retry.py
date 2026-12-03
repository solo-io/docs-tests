#!/usr/bin/env python3
"""Tests for rerunning a test that failed on a tool crash.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'

Helm 4's `--wait` can panic with "send on closed channel" partway through an
install that would have succeeded (agentgateway/website run 42271149023). The
runner reruns the whole test once for that crash and for nothing else, so these
tests pin both halves: the crash is retried, and real failures are not.
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from doc_test_run import (  # noqa: E402
    TOOL_CRASH_ATTEMPTS,
    TRANSIENT_DOWNLOAD_ATTEMPTS,
    TRANSIENT_DOWNLOAD_RETRY_DELAY_SECONDS,
    run_with_tool_crash_retry,
)

HELM_PANIC = (
    "Release \"agentgateway\" does not exist. Installing it now.\n"
    "panic: send on closed channel\n\n"
    "goroutine 490 [running]:\n"
    "github.com/fluxcd/cli-utils/pkg/kstatus/watcher.(*ObjectStatusReporter).newStatusCheckTaskFunc.func1()\n"
)


class FakeRuns:
    """Hands back the given results in order and counts the calls."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return dict(self.results.pop(0))


class ToolCrashRetryTests(unittest.TestCase):
    def test_a_pass_runs_once(self):
        runs = FakeRuns({"status": "passed", "checks": []})
        result = run_with_tool_crash_retry(runs, "page.md::t")
        self.assertEqual(runs.calls, 1)
        self.assertEqual(result["status"], "passed")
        self.assertNotIn("retried", result)

    def test_a_real_failure_is_not_retried(self):
        runs = FakeRuns({"status": "failed", "error": "error: no matches for kind \"HTTPRoute\""})
        result = run_with_tool_crash_retry(runs, "page.md::t")
        self.assertEqual(runs.calls, 1)
        self.assertNotIn("retried", result)

    def test_some_other_panic_is_not_retried(self):
        """A crashing pod whose logs a test prints is a real failure."""
        runs = FakeRuns({"status": "failed", "error": "panic: runtime error: index out of range"})
        run_with_tool_crash_retry(runs, "page.md::t")
        self.assertEqual(runs.calls, 1)

    def test_helm_panic_then_pass_is_marked_retried(self):
        runs = FakeRuns(
            {"status": "failed", "error": HELM_PANIC},
            {"status": "passed", "checks": ["✓ ok"]},
        )
        result = run_with_tool_crash_retry(runs, "page.md::t")
        self.assertEqual(runs.calls, 2)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["retried"], 1)

    def test_helm_panic_every_time_stops_at_the_limit(self):
        runs = FakeRuns(*[{"status": "failed", "error": HELM_PANIC}] * TOOL_CRASH_ATTEMPTS)
        result = run_with_tool_crash_retry(runs, "page.md::t")
        self.assertEqual(runs.calls, TOOL_CRASH_ATTEMPTS)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["retried"], TOOL_CRASH_ATTEMPTS - 1)


# kubectl's message when github.com refuses a release download for a moment
# (agentgateway/website run 46587542115).
GITHUB_618 = (
    'error: unable to read URL "https://github.com/kubernetes-sigs/gateway-api/releases/download/'
    'v1.7.0/standard-install.yaml", server reported 618 , status code=618'
)


class TransientDownloadRetryTests(unittest.TestCase):
    def run_with(self, runs):
        self.pauses = []
        return run_with_tool_crash_retry(runs, "page.md::t", sleep=self.pauses.append)

    def test_github_618_then_pass_is_marked_retried(self):
        runs = FakeRuns({"status": "failed", "error": GITHUB_618}, {"status": "passed", "checks": []})
        result = self.run_with(runs)
        self.assertEqual(runs.calls, 2)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["retried"], 1)
        self.assertEqual(self.pauses, [TRANSIENT_DOWNLOAD_RETRY_DELAY_SECONDS])

    def test_found_in_the_failed_step_output(self):
        runs = FakeRuns(
            {"status": "failed", "error": "exit 1", "failed_step": {"output_tail": GITHUB_618}},
            {"status": "passed", "checks": []},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 2)

    def test_curl_503_is_retried(self):
        runs = FakeRuns(
            {"status": "failed", "error": "curl: (22) The requested URL returned error: 503"},
            {"status": "passed", "checks": []},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 2)

    def test_helm_chart_618_is_retried(self):
        runs = FakeRuns(
            {"status": "failed", "error": "Error: failed to fetch https://github.com/grafana/helm-charts/"
             "releases/download/tempo-1.24.4/tempo-1.24.4.tgz : 618 jwt:expired"},
            {"status": "passed", "checks": []},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 2)

    def test_registry_connection_reset_is_retried(self):
        runs = FakeRuns(
            {"status": "failed", "error": 'Error: failed to perform "FetchReference" on source: Get '
             '"https://cr.kgateway.dev/v2/kgateway-dev/charts/kgateway/manifests/v2.6.0-main": read tcp '
             "10.1.1.16:47170->172.67.165.197:443: read: connection reset by peer"},
            {"status": "passed", "checks": []},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 2)

    def test_image_pull_5xx_from_the_events_is_retried(self):
        """The wait times out with no cause in its output; the 522 is in the pod events."""
        runs = FakeRuns(
            {"status": "failed",
             "error": "✗ wait for the kgateway control plane to be ready 186.86s [17 attempts]",
             "image_pull_errors": 'Failed to pull image "cr.kgateway.dev/kgateway-dev/kgateway:v2.6.0-main": '
             'failed to pull and unpack image "cr.kgateway.dev/kgateway-dev/kgateway:v2.6.0-main": '
             'failed to resolve reference "cr.kgateway.dev/kgateway-dev/kgateway:v2.6.0-main": '
             "unexpected status from HEAD request to "
             "https://cr.kgateway.dev/v2/kgateway-dev/kgateway/manifests/v2.6.0-main: 522 <none>"},
            {"status": "passed", "checks": []},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 2)

    def test_image_pull_404_is_not_retried(self):
        """A wrong image tag on the page is a real failure."""
        runs = FakeRuns(
            {"status": "failed", "error": "✗ wait for the pod to be ready",
             "image_pull_errors": 'Failed to pull image "ghcr.io/example/app:nope": '
             "unexpected status from HEAD request to https://ghcr.io/v2/example/app/manifests/nope: 404 Not Found"},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 1)

    def test_timeout_to_a_named_host_is_retried(self):
        runs = FakeRuns(
            {"status": "failed", "error": 'error: Get "https://github.com/kubernetes-sigs/gateway-api/releases/'
             'download/v1.7.0/standard-install.yaml": net/http: TLS handshake timeout'},
            {"status": "passed", "checks": []},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 2)

    def test_connection_reset_by_the_gateway_is_not_retried(self):
        """The tests' own requests go to an IP address; a reset there is a real failure."""
        runs = FakeRuns(
            {"status": "failed", "error": 'Get "https://172.18.0.3:8443/headers": read tcp '
             "172.18.0.1:5000->172.18.0.3:8443: read: connection reset by peer"},
        )
        self.run_with(runs)
        self.assertEqual(runs.calls, 1)

    def test_a_404_is_not_retried(self):
        """A wrong URL on the page is a real failure."""
        runs = FakeRuns({"status": "failed", "error": GITHUB_618.replace("618", "404")})
        self.run_with(runs)
        self.assertEqual(runs.calls, 1)
        self.assertEqual(self.pauses, [])

    def test_618_every_time_stops_at_the_limit(self):
        runs = FakeRuns(*[{"status": "failed", "error": GITHUB_618}] * TRANSIENT_DOWNLOAD_ATTEMPTS)
        result = self.run_with(runs)
        self.assertEqual(runs.calls, TRANSIENT_DOWNLOAD_ATTEMPTS)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["retried"], TRANSIENT_DOWNLOAD_ATTEMPTS - 1)


if __name__ == "__main__":
    unittest.main()
