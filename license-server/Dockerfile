FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY licenseserver ./licenseserver
COPY scripts ./scripts

ENV PYTHONUNBUFFERED=1

EXPOSE 9100

CMD ["uvicorn", "licenseserver.main:app", "--host", "0.0.0.0", "--port", "9100"]
