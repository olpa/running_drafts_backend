CRON_OPS_IMAGE_TAG ?= 0.1.0
CRON_OPS_IMAGE := running-drafts-cron-ops:$(CRON_OPS_IMAGE_TAG)

.DEFAULT_GOAL := help
.PHONY: help image

help:
	@printf '%s\n' \
	  'Targets' \
	  '  make image [CRON_OPS_IMAGE_TAG=0.1.0]  Build the cron-ops image'

image:
	docker build --pull --file Dockerfile --tag $(CRON_OPS_IMAGE) ..
