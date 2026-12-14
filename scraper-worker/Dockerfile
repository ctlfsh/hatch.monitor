FROM mcr.microsoft.com/playwright/python:v1.65.3-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --break-system-packages -r requirements.txt

COPY . .

USER pwuser
CMD ["python", "worker.py"]
