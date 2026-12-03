"""`log --reject MEAL_ID`: veto a match via POST /meals/{id}/rematch (API picks the replacement)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

import nutri_cli


def _ok(**over):
    res = {
        "name": "chicken tenders",
        "quantity": 3,
        "unit": "item",
        "status": "logged",
        "source_tier": "open_food_facts",
        "matched_food_name": "Chicken Tenders",
        "meal_id": 124,
        "kcal": 310.0,
        "error": None,
        "warnings": [],
        "replaced_meal_id": 123,
    }
    res.update(over)
    return res


def _failed(code):
    return _ok(
        status="failed",
        meal_id=None,
        kcal=None,
        replaced_meal_id=None,
        error={"error": "X", "detail": "nope", "code": code},
    )


def _http_error(status, body):
    request = httpx.Request("POST", "http://nutri-api/meals/123/rematch")
    response = httpx.Response(status, json=body, request=request)
    return httpx.HTTPStatusError("boom", request=request, response=response)


def run(argv, api_return=None, api_side_effect=None):
    with (
        patch.object(sys, "argv", ["nutri_cli.py", *argv]),
        patch.object(
            nutri_cli, "api_call", return_value=api_return, side_effect=api_side_effect
        ) as api,
    ):
        code = 0
        try:
            nutri_cli.main()
        except SystemExit as e:
            code = e.code
    return code, api


def test_reject_request_and_output(capsys):
    res = _ok(warnings=["w"])
    code, api = run(["log", "--reject", "123", "--reason", "16 kcal is wrong"], res)
    assert code == 0
    api.assert_called_once_with("POST", "/meals/123/rematch", {"reason": "16 kcal is wrong"})
    assert json.loads(capsys.readouterr().out) == res


def test_reason_omitted_sends_null_and_person(capsys):
    code, api = run(["log", "--reject", "7", "--person", "Henry"], _ok())
    assert code == 0
    api.assert_called_once_with("POST", "/meals/7/rematch", {"reason": None, "person": "Henry"})


def test_person_before_subcommand(capsys):
    _, api = run(["--person", "Henry", "log", "--reject", "7"], _ok())
    assert api.call_args.args[2]["person"] == "Henry"


@pytest.mark.parametrize(
    "result,expected",
    [
        (_failed("AI_NO_RESULT"), 3),
        (_failed("AI_ESTIMATE_FAILED"), 3),
        (_failed("INTERNAL_ERROR"), 1),
    ],
)
def test_failed_status_exit_codes_json_on_stdout(capsys, result, expected):
    code, _ = run(["log", "--reject", "1"], result)
    assert code == expected
    assert json.loads(capsys.readouterr().out) == result


def test_person_not_found_exits_2(capsys):
    body = {"code": "PERSON_NOT_FOUND", "detail": "no Zed", "known_persons": ["George"]}
    request = httpx.Request("POST", "http://x/meals/1/rematch")
    response = httpx.Response(404, json=body, request=request)
    with (
        patch.object(sys, "argv", ["nutri_cli.py", "log", "--reject", "1", "--person", "Zed"]),
        patch("httpx.Client.request", return_value=response),
        pytest.raises(SystemExit) as exc,
    ):
        nutri_cli.main()
    assert exc.value.code == 2
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "PERSON_NOT_FOUND" and err["known_persons"] == ["George"]


@pytest.mark.parametrize(
    "status,code_name",
    [
        (400, "NOTHING_TO_REJECT"),
        (409, "REMATCH_LIMIT"),
        (404, "NOT_FOUND"),
        (400, "VALIDATION_ERROR"),
    ],
)
def test_api_error_code_surfaced_exit_1(capsys, status, code_name):
    err = _http_error(status, {"error": "E", "detail": f"detail {code_name}", "code": code_name})
    code, _ = run(["log", "--reject", "9"], api_side_effect=err)
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {"error": f"detail {code_name}", "code": code_name}


def test_network_error_exit_1(capsys):
    code, _ = run(["log", "--reject", "9"], api_side_effect=httpx.ConnectError("down"))
    assert code == 1
    assert json.loads(capsys.readouterr().err)["code"] == "LOG_ERROR"


@pytest.mark.parametrize(
    "extra",
    [
        ["--recipe", "Chilli"],
        ["--servings", "2"],
        ["--name", "pie"],
        ["--quantity", "1"],
        ["--unit", "item"],
        ["--item", "pie|1|item"],
        ["--items-json", "[]"],
        ["--meal", "lunch"],
    ],
)
def test_mutually_exclusive(capsys, extra):
    code, api = run(["log", "--reject", "5", *extra])
    assert code == 1
    assert json.loads(capsys.readouterr().err)["code"] == "INVALID_ARGS"
    api.assert_not_called()


def test_reason_without_reject_rejected(capsys):
    code, api = run(["log", "--meal", "lunch", "--name", "pie", "--reason", "x"])
    assert code == 1
    assert json.loads(capsys.readouterr().err)["code"] == "INVALID_ARGS"
    api.assert_not_called()


def test_reason_too_long(capsys):
    code, api = run(["log", "--reject", "5", "--reason", "x" * 301])
    assert code == 1
    assert json.loads(capsys.readouterr().err)["code"] == "INVALID_ARGS"
    api.assert_not_called()


@pytest.mark.parametrize("bad", ["0", "-3", "abc", "1.5"])
def test_meal_id_must_be_positive_int(capsys, bad):
    code, api = run(["log", "--reject", bad])
    assert code == 2  # argparse usage error
    api.assert_not_called()


def test_plain_log_still_requires_meal(capsys):
    code, api = run(["log", "--name", "pie", "--quantity", "1", "--unit", "item"])
    assert code == 2
    assert "--meal" in capsys.readouterr().err
    api.assert_not_called()


def test_regular_log_unchanged(capsys):
    res = {"items": [{"status": "logged", "meal_id": 1, "warnings": ["w"]}]}
    code, api = run(
        ["log", "--meal", "lunch", "--name", "pie", "--quantity", "1", "--unit", "item"], res
    )
    assert code == 0
    assert api.call_args.args[1] == "/meals/log-items"


def test_rematch_gets_long_timeout():
    seen = {}

    class FakeClient:
        def __init__(self, timeout, **kw):
            seen["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, *a, **kw):
            return httpx.Response(
                200, json={"status": "logged"}, request=httpx.Request("POST", "http://x")
            )

    with patch.object(httpx, "Client", FakeClient):
        nutri_cli.api_call("POST", "/meals/42/rematch", {"reason": None})
    assert seen["timeout"].read == 300.0
