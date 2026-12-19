import config


def test_default_mode_is_supabase() -> None:
    assert config.resolve_mode("localhost", "") == "supabase"
    assert config.resolve_mode("127.0.0.1", "") == "supabase"
    assert config.resolve_mode("radu.ro", "") == "supabase"


def test_local_opt_in_allowed_on_localhost() -> None:
    assert config.resolve_mode("localhost", "?mode=local") == "local"
    assert config.resolve_mode("127.0.0.1", "?foo=1&mode=local") == "local"
    assert config.resolve_mode("LOCALHOST", "?mode=LOCAL") == "local"


def test_local_opt_in_blocked_in_production() -> None:
    assert config.resolve_mode("radu.ro", "?mode=local") == "supabase"
    assert config.resolve_mode("radustoenescu.github.io", "?mode=local") == "supabase"


def test_unknown_mode_falls_back_to_supabase() -> None:
    assert config.resolve_mode("localhost", "?mode=somethingelse") == "supabase"
    assert config.resolve_mode("localhost", "?mode=supabase") == "supabase"
