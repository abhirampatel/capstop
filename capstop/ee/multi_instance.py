# SPDX-License-Identifier: LicenseRef-Capstop-Commercial
"""multi_instance: more than one live instance on one Postgres ledger, up to the licensed max_instances."""


def max_instances(lic) -> int:
    return max(1, int(lic.max_instances()))
