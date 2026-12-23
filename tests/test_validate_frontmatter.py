import pytest

from validate_frontmatter import _parse_yaml_value, _yaml_quote


@pytest.mark.parametrize("text", ['Say "hi": ok', r"C:\tmp: x", "1.0", "true", "plain", "it's: fine"])
def test_quoting_round_trips(text):
    assert _parse_yaml_value(_yaml_quote(text)) == text
