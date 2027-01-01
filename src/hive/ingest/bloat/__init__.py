"""The bloat and relevance pass over the document records of a job.

`rules` says what code takes out and what looks like bloat but needs a judge. `clean` applies
the standing removals to the records and checks the result. `judge` puts the grey zone on the
escalation ladder. `restore` brings an element back with a correction.
"""
