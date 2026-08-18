# Remote Runner Protocol

Remote runners execute whitelisted commands against a specific Git commit. They never receive free-form shell commands from agents.

## Test Job

```json
{
  "job_id": "job_001",
  "project_id": "project_001",
  "task_id": "task_001",
  "repo_url": "git@example.com:team/app.git",
  "branch": "agent/task-001",
  "commit_sha": "abc123",
  "test_profile": "integration",
  "command_id": "run_integration_tests",
  "timeout_seconds": 1800,
  "artifacts": [
    "test-results/junit.xml",
    "test-results/report.json",
    "logs/test.log"
  ]
}
```

## Allowed Commands

- `run_unit_tests`
- `run_integration_tests`
- `run_e2e_tests`
- `build_image`
- `deploy_test_env`
- `cleanup_workspace`

## Result Callback

```json
{
  "job_id": "job_001",
  "status": "passed",
  "summary": "42 tests passed",
  "junit_path": "test-results/junit.xml",
  "report_path": "test-results/report.json",
  "log_path": "logs/test.log",
  "failures": []
}
```

## Security Rules

- `command_id` must be whitelisted.
- `commit_sha` is required.
- `timeout_seconds` must be positive and capped by the control plane.
- The configured script directory and payload directory must be current-user-owned
  directories with no group/world permissions. Whitelisted scripts and payloads
  must be regular, non-symlink files; the payload path must remain inside the
  configured payload directory after canonicalization.
- Callback signing is required before production use.
- Remote runners should report results through `POST /test-jobs/{job_id}/callback`.
