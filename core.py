"""Pure Python logic shared between browser MicroPython and local CPython tests."""


def greet(name: str) -> str:
    """Return a greeting for the given name."""
    cleaned = name.strip() or "World"
    return f"Hello, {cleaned}! Running plain Python in your browser."


def next_count(current: int) -> int:
    """Return the incremented click count."""
    return current + 1
