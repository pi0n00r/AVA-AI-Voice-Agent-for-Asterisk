from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / "docker-compose.llama-moe.yml"


def test_llama_moe_uses_the_private_ava_network():
    source = OVERLAY.read_text(encoding="utf-8")
    service = yaml.safe_load(source)["services"]["llama_moe"]

    assert "network_mode" not in service
    assert service["networks"] == ["ava"]
    host_index = service["command"].index("--host")
    assert service["command"][host_index + 1] == "${LLAMA_MOE_HOST:-0.0.0.0}"
    assert "http://llama_moe:${LLAMA_MOE_PORT:-8081}/v1" in source


def test_llama_moe_example_uses_the_maintained_compose_layout():
    source = OVERLAY.read_text(encoding="utf-8")

    assert "--project-directory . --env-file .env" in source
    assert "-f deploy/docker/compose.yaml -f docker-compose.llama-moe.yml" in source
    assert "docker-compose.yml" not in source
    assert "docs/LOCAL_ONLY_SETUP.md" in source
