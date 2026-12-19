# Splitdumb

Serverless browser Python app using **PyScript (MicroPython)** + **Pico.css** + **Supabase Auth**, with **`uv`** managing local dev tooling.

## Local Development

```bash
# Install dev dependencies (pytest, ruff)
uv sync

# Run unit tests
uv run pytest

# Lint
uv run ruff check .

# Serve locally
uv run python -m http.server 8000
```

### Switching Backends Locally
- **Supabase (default):** http://localhost:8000/
- **Local unauthenticated dev mode (`localStorage`):** http://localhost:8000/?mode=local

*(Note: `?mode=local` is only honored on `localhost` / `127.0.0.1` and is always ignored in production.)*
