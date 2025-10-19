from pathlib import Path

from main import parse_rules, ALLOW_RULES, DENY_RULES, Rule, get_elements_to_copy, get_files_to_copy

def test_simple():
    rules = [
        "D:/",
        "!D:/NotThis",
        "D:/NotThis/ButThis",
    ]

    files = [
        Path("D:/"),
        Path("D:/Dis"),
        Path("D:/Dis/oh_yeah.txt"),
        Path("D:/NotThis"),
        Path("D:/NotThis/ButThis"),
        Path("D:/NotThis/Ever"),
        Path("D:/NotThis/Ever/nuh_uh.txt"),
    ]

    parse_rules(rules)

    expected_allow_rules = {
        files[0]: Rule(-1),
        files[3]: Rule(-3),
        files[4]: Rule(-3),
    }

    expected_deny_rules = {
        files[0]: Rule(-3),
        files[3]: Rule(-2),
        files[4]: Rule(-4),
    }

    assert ALLOW_RULES == expected_allow_rules
    assert DENY_RULES == expected_deny_rules

    all_elements = []
    for rule in ALLOW_RULES:
        all_elements.extend(get_elements_to_copy(rule))

    expected_elements = [files[1], files[4]]

    assert all_elements == expected_elements

    all_files = []
    for element in all_elements:
        all_files.extend(get_files_to_copy(element))

    expected_files = [files[2], files[5]]

    assert all_files == expected_files

def test_duplicates():
    rules = [
        "D:/",
        "D:/Stuff",
        "D:/NotThis",
        "!D:/NotThis",
        "D:/NotThis/ButThis",
        "!D:/",
    ]

    parse_rules(rules)

    expected_allow_rules = {
        Path("D:/"): Rule(-1),
        Path("D:/Stuff"): Rule(-2),
        Path("D:/NotThis"): Rule(-2),
        Path("D:/NotThis/ButThis"): Rule(-3),
    }

    expected_deny_rules = {
        Path("D:/"): Rule(-2),
        Path("D:/NotThis"): Rule(-3),
    }

    assert ALLOW_RULES == expected_allow_rules
    assert DENY_RULES == expected_deny_rules

def test_only_files():
    pass
