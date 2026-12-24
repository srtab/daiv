"""Claude Code plugins a person installs from a git repository or an https archive, for themselves or, as an admin, for
everyone. A global plugin hides every personal one of its name.

A plugin installs in two fetches (``services``): the first builds a review and stores nothing, the second fetches the
reviewed version again and stores it only when both digests match. ``sources`` fetches from git, ``platform`` decides
when it does so with DAIV's own access, ``archives`` fetches and unpacks archives, ``manifest`` reads what the plugin
adds and what DAIV skips, ``storage`` keeps each version's archive once.
"""
