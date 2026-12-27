"""License-gated loader: the only place core code imports the paid modules (capstop/ee/).

A paid module is imported only when the current license carries its feature claim. If the
ee/ directory is absent (the free build), every paid surface behaves as unlicensed.
"""

import importlib
import importlib.util
import os

_ROOT = os.path.dirname(os.path.abspath(__file__)) + os.sep

PAID_MODULES = {
    "team_budgets": "capstop.ee.teams",
    "multi_instance": "capstop.ee.multi_instance",
    "signed_webhooks": "capstop.ee.signed_webhooks",
    "client_budgets": "capstop.ee.clients",
    "rebill_export": "capstop.ee.rebill_export",
}


def _import(name: str):
    """Import a paid module only if it ships inside this capstop tree (a free build has no ee/,
    and an editable-install finder must not pull ee/ in from another checkout)."""
    try:
        spec = importlib.util.find_spec(name)
        if spec is None or not os.path.abspath(spec.origin or "").startswith(_ROOT):
            return None
        return importlib.import_module(name)
    except ImportError:
        return None


def module(feature: str, lic):
    """The ee module for `feature`, or None when unlicensed or not shipped."""
    if lic is None or not lic.has(feature):
        return None
    return _import(PAID_MODULES[feature])


def max_instances(lic) -> int:
    """Licensed live-instance cap; the core alone allows 1 (S3)."""
    m = module("multi_instance", lic)
    return m.max_instances(lic) if m is not None else 1


def billing_module():
    """T3-15 vendor billing: gated by CAPSTOP_BILLING=on (vendor-side), not by a customer license claim."""
    return _import("capstop.ee.billing")
