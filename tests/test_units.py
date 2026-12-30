from pyinfra.facts.util.units import parse_human_readable_size


def test_parse_human_readable_size():
    example_strings = [
        "1024b",
        "10.43 KB",
        "11 GB",
        "343.1 MB",
        "10.43KB",
        "11GB",
        "343.1MB",
        "10.43 kb",
        "11 gb",
        "343.1 mb",
        "10.43kb",
        "11gb",
        "343.1mb",
        "1024Kib",
        "10.43 KiB",
        "11 GiB",
        "343.1 MiB",
        "10.43KiB",
        "11GiB",
        "343.1MiB",
        "10.43 kib",
        "11 gib",
    ]
    for example_string in example_strings:
        print(example_string, parse_human_readable_size(example_string))


def test_parse_human_readable_size_without_unit():
    # A bare number is a number of bytes, not a parse error.
    assert parse_human_readable_size("1024") == 1024
    assert parse_human_readable_size("0") == 0


def test_parse_human_readable_size_with_surrounding_whitespace():
    assert parse_human_readable_size(" 10GB") == 10**10
    assert parse_human_readable_size(" 512MiB ") == 512 * 2**20
    assert parse_human_readable_size(" 42 KB ") == 42 * 10**3
    assert parse_human_readable_size(" 1024 ") == 1024
