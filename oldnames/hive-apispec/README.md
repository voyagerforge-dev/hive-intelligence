# vf-hive-apispec

`hive-apispec` is now part of [`vf-hive`](https://pypi.org/project/vf-hive/), one distribution with one
`hive` command. This is the last release under this name. It holds no code of its own: it depends
on `vf-hive` and keeps the `hiveapispec` imports and commands working.

Move to the new package:

```bash
pip uninstall vf-hive-apispec
pip install "vf-hive"
```

Then import `hive.apispec` in place of `hiveapispec`, and run `hive apispec`. Move every `vf-hive-*` pin
you hold at the same time.

[github.com/voyagerforge-dev/hive-intelligence](https://github.com/voyagerforge-dev/hive-intelligence)
