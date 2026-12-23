# One-command run. Linux + bash. Local only. `make help` lists targets.
.PHONY: help run fake up down clean-stack ps
help:
	@echo "make run          SQLite: build .venv from requirements.lock, serve on 127.0.0.1:8787 (./run.sh)"
	@echo "make fake         SQLite, no-key demo with a fake upstream (./run.sh fake)"
	@echo "make up           Compose: Caddy + Capstop + Postgres on 127.0.0.1:80/443 (deploy/stack.sh up)"
	@echo "make down         stop the compose stack, keep data"
	@echo "make clean-stack  stop the compose stack and delete its volumes"
run:
	./run.sh
fake:
	./run.sh fake
up:
	deploy/stack.sh up
down:
	deploy/stack.sh down
clean-stack:
	deploy/stack.sh clean
ps:
	deploy/stack.sh ps
