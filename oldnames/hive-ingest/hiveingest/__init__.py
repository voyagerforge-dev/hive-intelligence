"""`hiveingest` is now `hive.ingest`, in the `vf-hive` distribution."""
from hive.core.renamed import alias

alias(__name__, "hive.ingest")
