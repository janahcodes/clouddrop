# One container for any host that runs Docker: no AWS account,
# files kept on the container's own disk and deleted after 24 hours.
FROM python:3.12-slim

RUN useradd -m -u 1000 app
WORKDIR /home/app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
USER app

ENV DATA_DIR=/tmp/clouddrop \
    MAX_STORED_BYTES=1000000000 \
    PORT=7860
EXPOSE 7860

# --proxy-headers: the host's front door speaks https, so links and QR codes
# must say https too.
CMD uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips '*'
