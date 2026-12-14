# SPDX-License-Identifier: Apache-2.0

"""Infrastructure layer for atif-models.

The pydantic-ai adapter that serves every model host, the factory that
builds it for a model spec, the check that a host has a credential, and the
``ATIF_SQL_``-prefixed env settings. Everything here imports DOWN into
``domain`` only.
"""
