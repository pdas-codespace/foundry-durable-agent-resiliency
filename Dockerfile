FROM python:3.13-slim
WORKDIR /app
COPY requirements-azure.txt .
RUN pip install --no-cache-dir -r requirements-azure.txt
COPY credit_review credit_review
USER 65532:65532
ENTRYPOINT ["python", "-m", "credit_review", "azure"]
