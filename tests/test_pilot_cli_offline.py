"""Offline validation only. Never invoke the pilot or a provider."""
import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pilot_example", root / "tools/pilot_one_task_local.py")
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def test_pilot_cli_requires_fresh_approval_and_exact_route():
    with patch.object(pilot, "HTTPConnection") as connection:
        for args in ([], ["--model", "different", "--confirm-new-approval"]):
            with pytest.raises(SystemExit) as exc:
                pilot.parse_args(args)
            assert exc.value.code == 2
        assert pilot.parse_args(["--confirm-new-approval"]).model == "gemma4:e4b"
        connection.assert_not_called()


@pytest.mark.parametrize("reply", [b'{"model":"other","done":true}', b'{"model":"gemma4:e4b","done":false}'])
def test_unexpected_provider_response_is_rejected(reply):
    with patch.object(pilot, "HTTPConnection") as connection:
        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = reply
        with pytest.raises(RuntimeError, match="unexpected"):
            pilot.ollama_chat("synthetic")
        connection.return_value.close.assert_called_once()
