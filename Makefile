test:
	python3 -m unittest discover -s tests -v

# The live signals-service contract. Separate from `test` on purpose: it
# touches the network, so it must never be able to turn the hermetic suite
# red for a provider outage. Checks whatever ROBOFOLIO_SIGNALS_BASE points
# at, so it can be aimed at QA as easily as production.
contract:
	python3 -m unittest discover -s contract -t . -v

.PHONY: test contract
