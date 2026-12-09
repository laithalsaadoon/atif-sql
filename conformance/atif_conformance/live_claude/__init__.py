# SPDX-License-Identifier: Apache-2.0

"""Record Claude Code sessions by driving the installed CLI against a local stand-in.

The live source for Claude Code needs session files written by the real
``claude`` binary at its own version, with no person, no model and no secret
in the loop. This package is how it gets them:

* :mod:`.scenarios`: the scripted scenarios, read from
  ``conformance/scenarios/claude-code/*.json``. A scenario is the prompts to
  give the CLI and, for each conversation the CLI opens, the answers the
  model would have given, turn by turn.
* :mod:`.standin`: a stand-in for the Anthropic Messages endpoint on the
  loopback interface. It answers each request with the scripted turn the
  request has reached, streams when the CLI asks for a stream, and keeps a
  log of every request it received.
* :mod:`.recorder`: builds the throwaway home, config directory and project,
  runs the CLI once per prompt with ``ANTHROPIC_BASE_URL`` pointed at the
  stand-in, and checks that every scripted turn was asked for and every
  session file was written.

:mod:`atif_conformance.sources.live_claude` is the session source built on it.
"""
