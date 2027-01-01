"""`hivedbparse` is now `hive.dbparse`, in the `vf-hive` distribution."""
from hive.core.renamed import alias

alias(__name__, "hive.dbparse")
