"""Power Dialer: super_admin, Head Manager and dev only (owner, 2026-12-02)."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.cold_dialer.router import _require_power, router


@pytest.mark.parametrize("role", ["super_admin", "head", "dev"])
def test_allowed(role):
    user = SimpleNamespace(role=role)
    assert _require_power(user) is user


@pytest.mark.parametrize("role", ["agent", "lead", "manager", "tenant_admin", "admin"])
def test_refused(role):
    with pytest.raises(HTTPException) as e:
        _require_power(SimpleNamespace(role=role))
    assert e.value.status_code == 403


def test_every_route_is_gated():
    for r in router.routes:
        assert any(d.call is _require_power for d in r.dependant.dependencies), r.path
