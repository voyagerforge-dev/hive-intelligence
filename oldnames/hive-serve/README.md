# vf-hive-serve

`hive-serve` is now part of [`vf-hive`](https://pypi.org/project/vf-hive/), one distribution with one
`hive` command. This is the last release under this name. It holds no code of its own: it depends
on `vf-hive` and keeps the `hiveserve` imports and commands working.

Move to the new package:

```bash
pip uninstall vf-hive-serve
pip install "vf-hive[serve]"
```

Then import `hive.serve` in place of `hiveserve`, and run `hive serve` and `hive eval-deep`. Move every `vf-hive-*` pin
you hold at the same time.

[github.com/voyagerforge-dev/hive-intelligence](https://github.com/voyagerforge-dev/hive-intelligence)
