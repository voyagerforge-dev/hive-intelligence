# vf-hive-gen

`hive-gen` is now part of [`vf-hive`](https://pypi.org/project/vf-hive/), one distribution with one
`hive` command. This is the last release under this name. It holds no code of its own: it depends
on `vf-hive` and keeps the `hivegen` imports and commands working.

Move to the new package:

```bash
pip uninstall vf-hive-gen
pip install "vf-hive"
```

Then import `hive.gen` in place of `hivegen`, and run `hive cards <tool>` and `hive index generate`. Move every `vf-hive-*` pin
you hold at the same time.

[github.com/voyagerforge-dev/hive-intelligence](https://github.com/voyagerforge-dev/hive-intelligence)
