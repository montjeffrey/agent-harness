"""Which files a shell command names as its output."""

from __future__ import annotations

import re

# A word is plain text in which these characters stand for what is not.
UNKNOWN = "\ue000"  # a part that only the running command knows
LISTED = "\ue001"  # such a part that is a name out of another command's output
_LISTS = range(0xE100, 0xE500)  # the same for a list of which more is known
OF_LIST = re.compile(f"[{LISTED}{chr(_LISTS[0])}-{chr(_LISTS[-1])}]")
