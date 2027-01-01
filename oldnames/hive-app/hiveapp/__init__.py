"""`hiveapp` is now `hive.app`, in the `vf-hive` distribution."""
from hive.core.renamed import alias

alias(__name__, "hive.app")
