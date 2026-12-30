IMAGE_TAG ?= 0.1.0
APPLICATION_IMAGE := running-drafts-backend:$(IMAGE_TAG)

.DEFAULT_GOAL := help
.PHONY: help image test

help:
	@printf '%s\n' \
	  'Targets' \
	  '  make image [IMAGE_TAG=0.1.0]  Build the backend API image' \
	  '  make test                     Run Ruff and pytest'

image:
	docker build --pull --target api --tag $(APPLICATION_IMAGE) .

test:
	uv run ruff check src tests
	uv run pytest -q
