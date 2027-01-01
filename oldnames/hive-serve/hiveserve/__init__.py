"""`hiveserve` is now `hive.serve`, in the `vf-hive` distribution."""
from hive.core.renamed import alias

alias(__name__, "hive.serve")
