"""Claude Code plugins a person installs from a git repository.

A plugin installs in two fetches (``services``): the first builds a review and stores nothing, the second fetches the
reviewed commit again and stores it only when both digests match. ``sources`` fetches, ``manifest`` reads what the
plugin adds and what DAIV skips, ``storage`` keeps each version's archive once.
"""
