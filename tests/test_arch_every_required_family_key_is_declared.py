"""FAMILY-KEY-DECLARED: a lab-commons change reading a family key lands only once hosts-config main declares it.

lab-commons 6c0a95241 moved callers to ``[storage] objects``/``objects_cap`` while hosts-config declared only
``runs``: uploads refused for hours and nothing refused at land time. The required keys are this checkout's own
``lab_commons.storage.FAMILY_KEYS``; the body is :mod:`dev_lab.dev.famtests.familykeys`. The clone read is the one the
LIVE machine file names (``live_machine_file``); where none is reachable, as on a hosted runner, it does not apply.
"""

from __future__ import annotations

import pytest
from dev_lab.dev.famtests.familykeys import assert_family_keys_declared


@pytest.mark.not_applicable
@pytest.mark.usefixtures('live_machine_file')
def test_every_required_family_key_is_declared_on_hosts_config_main() -> None:
    assert_family_keys_declared(clone=None)
