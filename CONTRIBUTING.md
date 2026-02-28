# Contributing

Thanks for your interest in contributing to metabase-snapshot!

## Development setup

```bash
git clone https://github.com/jriso/metabase-snapshot.git
cd metabase-snapshot
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Running from source

```bash
# Via CLI entrypoint
metabase-snapshot --help

# Via module
python -m metabase_snapshot --help
```

## Running tests

```bash
python -m unittest discover -s tests -v
```

## Making changes

1. Fork the repo and create a branch from `main`
2. Make your changes
3. Test against a real Metabase instance if possible
4. Open a pull request with a clear description of the change

## Code style

- Keep it simple. The codebase is intentionally minimal (~1500 lines total).
- No external linters or formatters are enforced yet. Just be consistent with existing code.
- Type hints are used where they improve readability.

## Reporting bugs

Open an issue with:
- Your Python version and OS
- The Metabase version you're connecting to
- The command you ran and the error output
