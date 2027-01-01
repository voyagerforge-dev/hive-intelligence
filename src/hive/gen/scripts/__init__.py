"""The `hive cards` and `hive index` subcommands.

Every module here is a thin `main()` around functions that live elsewhere in `hive.gen`: what
decides whether two memories conflict, or which `product:` values are valid, is the library, and
these only read argv and print. `hive.cli.GROUPS` names each one as a subcommand. A module whose
name starts with an underscore is a private helper with no subcommand, as `_gateway` is for the
conflict-scoring gateway two commands read; `tests/cli/test_wheel.py` holds every public module
to having one.
"""
