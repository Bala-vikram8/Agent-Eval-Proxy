COMPOSE = docker compose
OFFLINE = docker compose -f docker-compose.yml -f docker-compose.offline.yml

.PHONY: up demo offline offline-demo eval eval-local down test bench e2e

up:            ## stack against OpenAI, needs OPENAI_API_KEY and PROXY_API_KEY in .env
	$(COMPOSE) up --build -d

demo:          ## send the labelled tickets through the proxy
	$(COMPOSE) --profile demo run --build --rm demo

offline:       ## whole stack against the mock upstream, no key needed
	$(OFFLINE) up --build -d

offline-demo:
	$(OFFLINE) --profile demo run --build --rm demo

eval:          ## offline stack, run the labelled cases, check tool, account, amount and judge; non zero exit on a miss
	$(OFFLINE) up --build -d
	$(OFFLINE) --profile demo run --build --rm eval-cases

eval-local:    ## the same check without Docker, needs TEST_DATABASE_URL
	pytest tests/test_agent_cases.py -s -v

down:
	$(OFFLINE) --profile demo down

test:          ## needs TEST_DATABASE_URL, see README
	pytest

bench:         ## proxy overhead, needs TEST_DATABASE_URL
	python bench/overhead.py

e2e:           ## builds images and checks the full offline stack
	scripts/e2e_offline.sh
