"""_child.py's own start-up safety.

The lane-readiness start-up check imports every module and calls its ``main()``
with nothing set up; a module whose ``main()`` reads stdin, sets a process-wide
resource limit, or hangs waiting for a request fails that check. ``_child.main()``
must do none of those: the real serving loop is ``_serve()``, reached only from
the ``__main__`` guard, never from ``main()``.
"""

from __future__ import annotations

import resource

import pytest

from ad_mcp import _child


def test_calling_main_raises_systemexit_and_sets_no_resource_limit_on_the_caller(capsys):
    """Fails if _child.main() goes back to being the serving loop."""
    before = resource.getrlimit(resource.RLIMIT_CPU)

    with pytest.raises(SystemExit) as excinfo:
        _child.main()

    assert excinfo.value.code == 2
    assert resource.getrlimit(resource.RLIMIT_CPU) == before  # no rlimit touched this process
    assert capsys.readouterr().err  # one readable line was printed
