FROM python:3.11-slim
WORKDIR /app
COPY services/provisioning/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services/common.py .
COPY services/provisioning/app ./app
USER 10001:10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
