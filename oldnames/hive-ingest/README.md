# vf-hive-ingest

`hive-ingest` is now part of [`vf-hive`](https://pypi.org/project/vf-hive/), one distribution with one
`hive` command. This is the last release under this name. It holds no code of its own: it depends
on `vf-hive` and keeps the `hiveingest` imports and commands working.

Move to the new package:

```bash
pip uninstall vf-hive-ingest
pip install "vf-hive[ingest]"
```

Then import `hive.ingest` in place of `hiveingest`, and run `hive ingest`. Move every `vf-hive-*` pin
you hold at the same time.

[github.com/voyagerforge-dev/hive-intelligence](https://github.com/voyagerforge-dev/hive-intelligence)
