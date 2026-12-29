# Contributing

1. Keep `psi_gate.py` strictly Python 3.10+ standard-library only (zero runtime dependencies).
2. Add or update unit tests in `tests/test_psi_gate.py` using synthetic `/proc` fixtures so tests pass offline on Linux, macOS, and Windows.
3. Run `python3 -m unittest discover -s tests -v` before opening a pull request.
