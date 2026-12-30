FROM --platform=linux/amd64 python:3.12-slim-bookworm

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm -f /tmp/requirements.txt

WORKDIR /harness
COPY vnpt_agent /harness/vnpt_agent
COPY wheels/py312-linux.tar /opt/vnpt_wheels/py312-linux.tar

ENV VNPT_WHEELHOUSE_DIR=/opt/vnpt_wheels/py312-linux \
    VNPT_OFFLINE=1 \
    VNPT_PACER_RPM=28 \
    VNPT_SWIFT_THINKING=1 \
    VNPT_CRITIC=1 \
    VNPT_PRO_TURN_CAP=24 \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    PYTHONDONTWRITEBYTECODE=1

RUN chmod -R a+rX /harness/vnpt_agent /opt/vnpt_wheels
