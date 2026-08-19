import json
from pathlib import Path

from agent_dev_platform.deployment import InstallRecord, SCHEMA_VERSION


class DeploymentTestSupport:
    @staticmethod
    def _write_install_record(
        install_root: Path, data_dir: Path, codex_home: Path
    ) -> None:
        record = InstallRecord(
            schema_version=SCHEMA_VERSION,
            installation_id="test-installation",
            version="0.1.0",
            install_root=str(install_root),
            data_dir=str(data_dir),
            db_path=str(data_dir / "state.sqlite"),
            endpoint_path=str(data_dir / "endpoint.json"),
            codex_home=str(codex_home),
            runtime_path=str(install_root / "venv"),
            previous_runtime_path=None,
        )
        marker = install_root / ".agent-dev-platform-install"
        marker.write_text(json.dumps(record.__dict__) + "\n", encoding="utf-8")
        marker.chmod(0o600)

    @staticmethod
    def _fake_codex(root: Path) -> Path:
        bin_dir = root / "fake-bin"
        bin_dir.mkdir()
        codex = bin_dir / "codex"
        codex.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "state=${FAKE_CODEX_STATE:?}\n"
            "mkdir -p \"$state\"\n"
            "if [ \"$*\" = 'plugin list --json' ]; then\n"
            "  if [ -f \"$state/plugin\" ]; then printf '%s\\n' '{\"installed\":[{\"pluginId\":\"agent-dev-platform@agent-dev-platform\"}]}'\n"
            "  else printf '%s\\n' '{\"installed\":[]}'\n"
            "  fi\n"
            "elif [ \"$*\" = 'plugin marketplace list --json' ]; then\n"
            "  if [ -f \"$state/marketplace\" ]; then source=$(cat \"$state/marketplace\"); printf '{\"marketplaces\":[{\"name\":\"agent-dev-platform\",\"marketplaceSource\":{\"source\":\"%s\"}}]}\\n' \"$source\"\n"
            "  else printf '%s\\n' '{\"marketplaces\":[]}'\n"
            "  fi\n"
            "elif [ \"$1 $2 $3\" = 'plugin marketplace add' ]; then\n"
            "  printf '%s\\n' \"$4\" > \"$state/marketplace\"\n"
            "  printf '%s\\n' '{\"ok\":true}'\n"
            "elif [ \"$1 $2 $3\" = 'plugin marketplace remove' ]; then\n"
            "  rm -f \"$state/marketplace\"\n"
            "elif [ \"$1 $2\" = 'plugin add' ]; then\n"
            "  if [ \"${FAKE_CODEX_FAIL_ADD_ONCE:-0}\" = 1 ] && [ ! -f \"$state/failed-add\" ]; then touch \"$state/failed-add\"; exit 9; fi\n"
            "  : > \"$state/plugin\"\n"
            "  printf '%s\\n' '{\"ok\":true}'\n"
            "elif [ \"$1 $2\" = 'plugin remove' ]; then\n"
            "  rm -f \"$state/plugin\"\n"
            "else\n"
            "  exit 64\n"
            "fi\n",
            encoding="utf-8",
        )
        codex.chmod(0o700)
        return bin_dir
