# Checked with: mypy --disallow-any-expr --follow-imports=silent tests/typing/valid/host.py
from typing_extensions import assert_type

from pyinfra import host

assert_type(host.name, str)
assert_type(host.groups, list[str])
assert_type(host.connect(reason=True), None)
assert_type(host.connect(reason="Bootstrapping"), None)
assert_type(host.connect(), None)

for item in host.loop([1, 2]):
    assert_type(item, int)

with host.when(lambda: True):
    pass
