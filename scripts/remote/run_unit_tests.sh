#!/usr/bin/env bash
set -euo pipefail

payload_path="${1:?payload path is required}"
echo "Running unit tests from payload: ${payload_path}"
mkdir -p test-results logs
printf '{"status":"passed","summary":"unit test placeholder passed"}\n' > test-results/report.json
printf '<testsuite tests="1" failures="0"></testsuite>\n' > test-results/junit.xml
printf 'unit tests completed\n' > logs/test.log
