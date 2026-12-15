# ModelScope IO Project Instructions

This is a Python package project for assisting with ModelScope downloads. The project uses modern Python packaging with `pyproject.toml` only.

## Project Structure

- Command-line interface using argparse
- ModelScope download functionality
- IPV6 network support
- Modern Python packaging (pyproject.toml only)

## Key Components

- `src/ms_io/cli.py`: Command-line interface
- `src/ms_io/download/downloader.py`: Core download functionality
- `src/ms_io/utils.py`: Utility functions
- `pyproject.toml`: Complete project configuration (dependencies, dev tools, metadata)

## Installation

```bash
# Production install
pip install .

# Development install with all dev dependencies
pip install -e ".[dev]"
```

## Development Guidelines

- Follow PEP 8 style guidelines
- Use type hints where appropriate
- Test observable project behavior with representative cases
- Avoid Cartesian parameter combinations unless the dimensions interact
- Do not test trivial assignments, placeholder methods, or third-party internals
- Include docstrings for all public functions
- Use logging for debugging and status messages
- Use ruff for linting and formatting (replaces black, flake8, isort)

## Dependencies

All dependencies are managed in `pyproject.toml`:

### Production Dependencies
- `modelscope-hub`: Repository metadata
- `httpx`: For HTTP requests

### Development Dependencies
- `ruff`: For linting and formatting
- `pytest`: For testing
- `mypy`: For type checking
