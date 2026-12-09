# SPDX-License-Identifier: Apache-2.0

"""Where sessions come from: one module per source, each exporting its ``Source`` objects.

* :mod:`.fixtures`: the synthetic sessions committed under
  ``conformance/fixtures/``. Always there; the only source a pull request
  runs.
* :mod:`.local`: a directory of real sessions on the developer's machine,
  read in place.
* :mod:`.live_claude`, :mod:`.live_codex`: sessions recorded now, by driving
  the installed CLI through scripted scenarios against a local stand-in for
  its model endpoint.
"""
