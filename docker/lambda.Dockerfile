# AWS Lambda image (container image Lambda, x86_64). Built and pushed to ECR by `make deploy`.
FROM public.ecr.aws/lambda/python:3.12

ENV PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 NO_COLOR=1 TERM=dumb \
    DATA_DIR=/tmp/app/data LOGS_DIR=/tmp/app/logs
COPY requirements-server.txt ${LAMBDA_TASK_ROOT}/
RUN pip install -r ${LAMBDA_TASK_ROOT}/requirements-server.txt \
    && rm -rf /root/.cache
COPY app/ ${LAMBDA_TASK_ROOT}/app/
COPY scripts/__init__.py scripts/make_sample_products.py ${LAMBDA_TASK_ROOT}/scripts/
COPY server.py lambda_handler.py ${LAMBDA_TASK_ROOT}/
CMD ["lambda_handler.handler"]
