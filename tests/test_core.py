import core


def test_greet_default() -> None:
    assert core.greet("") == "Hello, World! Running plain Python in your browser."
    assert core.greet("   ") == "Hello, World! Running plain Python in your browser."


def test_greet_custom_name() -> None:
    assert core.greet("  Radu ") == "Hello, Radu! Running plain Python in your browser."


def test_next_count() -> None:
    assert core.next_count(0) == 1
    assert core.next_count(41) == 42
