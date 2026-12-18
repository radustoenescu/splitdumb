# Splitdumb (Hello World)

Minimal serverless browser Python app using **PyScript (MicroPython)** + **Pico.css**, with **`uv`** managing local dev tooling (tests, linting, local HTTP server).

## Local Development

```bash
# Install dev dependencies (pytest, ruff)
uv sync

# Run unit tests on shared pure-Python logic
uv run pytest

# Lint / format
uv run ruff check .

# Serve locally (PyScript requires HTTP, not file://)
uv run python -m http.server 8000
```

Then open http://localhost:8000 in your browser.
