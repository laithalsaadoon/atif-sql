# SPDX-License-Identifier: Apache-2.0

"""Pure domain layer for atif-models.

The model registry (frozen value objects, no I/O) and the
``LlmStructuredProvider`` port + error taxonomy + usage accounting. No SDK,
no env, no clock — infrastructure adapts to these shapes.
"""
