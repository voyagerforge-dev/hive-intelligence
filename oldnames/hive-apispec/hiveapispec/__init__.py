"""`hiveapispec` is now `hive.apispec`, in the `vf-hive` distribution."""
from hive.core.renamed import alias

alias(__name__, "hive.apispec")
