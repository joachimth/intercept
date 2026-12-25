"""National letters in POCSAG text (INTERCEPT_PAGER_CHARSET)."""

from routes.pager import national_letters, parse_multimon_output


def _alpha(text: str) -> dict[str, str]:
    return parse_multimon_output(f"POCSAG2400: Address:    1340  Function: 3  Alpha:   {text}")


def test_danish_letters_replace_the_bracket_codes():
    assert national_letters(_alpha("DAGENS PR\\VE TIL SK[LSK\\R"), "dk")["message"] == "DAGENS PRØVE TIL SKÆLSKØR"
    assert national_letters(_alpha("]rhus {|}"), "dk")["message"] == "Århus æøå"


def test_text_is_left_alone_without_a_charset_or_with_an_unknown_one():
    assert national_letters(_alpha("PR\\VE [1]"), "")["message"] == "PR\\VE [1]"
    assert national_letters(_alpha("PR\\VE [1]"), "xx")["message"] == "PR\\VE [1]"


def test_only_alpha_text_is_changed():
    tone = parse_multimon_output("POCSAG2400: Address:  854680  Function: 0")
    assert national_letters(tone, "dk")["message"] == "[Tone Only]"
    numeric = parse_multimon_output("POCSAG1200: Address:     500  Function: 2  Numeric: 555[12]")
    assert national_letters(numeric, "dk")["message"] == "555[12]"
    flex = parse_multimon_output("FLEX: hello [x]")
    assert national_letters(flex, "dk")["message"] == "hello [x]"
