import json

import pytest

from pyromind_runtime.domain.lineage_evidence import validate_archive_document


def recipe_command(template: str, body: str) -> str:
    metadata = json.dumps({"command_template": template}, separators=(",", ":"))
    return "# pyromind-dataset-recipe-v1 " + metadata + "\n" + body


def test_recipe_metadata_checks_decoded_command_and_runtime_body():
    script = 'export DF_API_KEY="$param"\nrun --api-key "${BINDING}"'
    command = recipe_command(script, script)
    assert r"\"$param\"" in command
    validate_archive_document({"command": command})
    validate_archive_document('{"api_key":"$param","password":null}')
    for template, body in [
        (script, "export DF_API_KEY=plain"),
        ("token=plain", script),
    ]:
        with pytest.raises(ValueError):
            validate_archive_document(recipe_command(template, body))


@pytest.mark.parametrize(
    "line",
    [
        'export DF_API_KEY="plain-value"',
        'export DF_API_KEY="${BINDING:-plain-value}"',
        'export DF_API_KEY="${BINDING}plain-value"',
        'export DF_API_KEY="$BINDING"plain-value',
        "export DF_API_KEY=${BINDING},plain-value",
        'run --api-key "${BINDING}plain"',
        'export DF_API_KEY="${BINDING"',
        "Authorization: Bearer synthetic-value",
    ],
)
def test_recipe_rejects_literal_or_mixed_credential_values(line):
    with pytest.raises(ValueError):
        validate_archive_document(recipe_command(line, "run"))


def test_recipe_rejects_duplicate_fields_and_invalid_declarations():
    header = "# pyromind-dataset-recipe-v1 "
    for declaration in [
        '{"api_key":"plain","api_key":"$param"}',
        '{"command":"token=plain","command":"safe"}',
        '{"command_template":invalid}',
        '["invalid recipe"]',
    ]:
        with pytest.raises(ValueError):
            validate_archive_document(header + declaration + "\nrun")
