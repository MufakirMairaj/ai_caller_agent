# AI Caller: build, test and deploy to AWS (Lambda + S3 + DynamoDB + SSM), all through Terraform.
#
#   make bootstrap      once: S3 bucket for Terraform state
#   make deploy         test -> build image -> push to ECR -> settings to SSM -> terraform apply -> smoke test
#   make twilio         point the Twilio number at the deployed URL
#   make help           everything else
#
# ENV=prod by default (infra/terraform/envs/$(ENV).tfvars). Needs: aws CLI (logged in), terraform, docker.

ENV        ?= prod
PROJECT    := ai-caller
REGION     ?= $(shell aws configure get region 2>/dev/null || echo ap-southeast-1)
PY         := $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)
TF         := terraform -chdir=infra/terraform
VARS       := -var-file=envs/$(ENV).tfvars
SSM_PREFIX := /$(PROJECT)/$(ENV)/
ACCOUNT     = $(shell aws sts get-caller-identity --query Account --output text)
STATE_BUCKET = $(PROJECT)-tfstate-$(ACCOUNT)
NEW_TAG    := $(shell date +%Y%m%d-%H%M%S)
TAG        ?= $(shell $(TF) output -raw image_tag 2>/dev/null)
REPO        = $(shell $(TF) output -raw ecr_repository_url 2>/dev/null || aws ecr describe-repositories --repository-names $(PROJECT)-$(ENV) --query 'repositories[0].repositoryUri' --output text)
URL         = $(shell $(TF) output -raw function_url 2>/dev/null)
BUCKET      = $(shell $(TF) output -raw data_bucket 2>/dev/null)
ENV_VAL     = $(shell grep -E '^$(1)=' .env 2>/dev/null | head -1 | cut -d= -f2- | sed -E 's/[[:space:]]+\#.*//')
CONFIG_HASH = $(shell $(PY) scripts/aws/config.py --prefix $(SSM_PREFIX) --hash-only)
TF_ENV      = TF_VAR_alert_email="$(call ENV_VAL,ALERT_EMAIL)"

.PHONY: help phone test bootstrap init plan ecr image config apply deploy smoke twilio twilio-show \
        data-push kb products-pull products-push orders-pull orders-push logs-pull logs rollback outputs

help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /	/' | expand -t 18

phone: ## local test phone: web page with a Call button (http://localhost:8080)
	$(PY) call_ui.py

test: ## run all tests (no network)
	$(PY) -m pytest -q

bootstrap: ## once per AWS account: create the Terraform state bucket
	terraform -chdir=infra/bootstrap init -input=false
	terraform -chdir=infra/bootstrap apply -input=false -var region=$(REGION)

init: ## connect Terraform to its state (S3, locking with a lock file)
	$(TF) init -input=false -reconfigure \
	  -backend-config="bucket=$(STATE_BUCKET)" -backend-config="key=$(ENV)/terraform.tfstate" \
	  -backend-config="region=$(REGION)" -backend-config="encrypt=true" -backend-config="use_lockfile=true"

ecr: init ## create the image registry (first deploy only)
	@aws ecr describe-repositories --repository-names $(PROJECT)-$(ENV) >/dev/null 2>&1 || \
	  $(TF_ENV) $(TF) apply -input=false -auto-approve $(VARS) \
	    -target=aws_ecr_repository.app -target=aws_ecr_lifecycle_policy.app

image: ## build the Lambda image (linux/amd64) and push it to ECR with a new tag
	docker build --platform linux/amd64 --provenance=false -f docker/lambda.Dockerfile -t $(REPO):$(NEW_TAG) .
	aws ecr get-login-password --region $(REGION) | docker login --username AWS --password-stdin $(firstword $(subst /, ,$(REPO)))
	docker push $(REPO):$(NEW_TAG)
	@echo $(NEW_TAG) > .last_image_tag

config: ## copy app settings + secrets from .env to SSM Parameter Store (SecureString)
	$(PY) scripts/aws/config.py --prefix $(SSM_PREFIX)

plan: init ## show what would change (uses the image tag currently deployed, or TAG=...)
	$(TF_ENV) $(TF) plan -input=false $(VARS) -var image_tag=$(TAG) -var config_version=$(CONFIG_HASH)

apply: init ## apply infrastructure with TAG (default: the image currently deployed)
	$(TF_ENV) $(TF) plan -input=false $(VARS) -var image_tag=$(TAG) -var config_version=$(CONFIG_HASH) -out=tfplan
	$(TF) apply -input=false tfplan

deploy: test ecr image config ## full release: tests, image, settings, infrastructure, smoke test
	$(MAKE) apply TAG=$$(cat .last_image_tag)
	$(MAKE) data-push
	$(MAKE) smoke

rollback: ## go back to an earlier image: make rollback TAG=20261116-120000
	@test -n "$(TAG)" || (echo "TAG=... required (see: aws ecr list-images --repository-name $(PROJECT)-$(ENV))"; exit 1)
	$(MAKE) apply TAG=$(TAG)

smoke: ## check the deployed server answers
	@echo "GET $(URL)/health"; curl -fsS --max-time 30 --retry 6 --retry-delay 5 --retry-all-errors "$(URL)/health" && echo && echo "Smoke test passed."

outputs: ## show URL, bucket, table, ...
	$(TF) output

twilio: ## point the Twilio number (TWILIO_PHONE_NUMBER in .env) at the deployed URL
	$(PY) scripts/aws/twilio_webhooks.py --number "$(call ENV_VAL,TWILIO_PHONE_NUMBER)" --url "$(URL)"

twilio-show: ## show where the Twilio number points now
	$(PY) scripts/aws/twilio_webhooks.py --number "$(call ENV_VAL,TWILIO_PHONE_NUMBER)" --show

data-push: ## first deploy: upload products.xlsx and the knowledge index if they're not in S3 yet
	-@$(PY) scripts/aws/data.py --bucket $(BUCKET) push products 2>/dev/null || echo "products.xlsx already in S3 (use make products-pull / products-push to change it)"
	-@$(PY) scripts/aws/data.py --bucket $(BUCKET) push kb 2>/dev/null || echo "knowledge index already in S3 (use make kb to update it)"

kb: ## re-index data/kb (FAQ/policy documents) and upload the index
	$(PY) scripts/ingest.py
	$(PY) scripts/aws/data.py --bucket $(BUCKET) push kb --force

products-pull: ## download products.xlsx from S3 to edit prices / stock
	$(PY) scripts/aws/data.py --bucket $(BUCKET) pull products

products-push: ## upload your edited products.xlsx (refused if a call changed stock meanwhile)
	$(PY) scripts/aws/data.py --bucket $(BUCKET) push products

orders-pull: ## download orders.xlsx (orders, calls, escalations, callbacks, email log)
	$(PY) scripts/aws/data.py --bucket $(BUCKET) pull orders

orders-push: ## upload orders.xlsx after changing statuses (refused if a new order came in meanwhile)
	$(PY) scripts/aws/data.py --bucket $(BUCKET) push orders

logs-pull: ## download call transcripts to logs/
	$(PY) scripts/aws/data.py --bucket $(BUCKET) pull logs

logs: ## follow the server log live (printed emails show up here)
	aws logs tail /aws/lambda/$(PROJECT)-$(ENV) --follow --format short
