"""Refuse every network call a Python process makes, from its start.

Python imports `sitecustomize` at start-up. Never import it from a test: it would refuse the
test process too."""

import sys

from refusal import refuse_the_network

sys.addaudithook(refuse_the_network)
