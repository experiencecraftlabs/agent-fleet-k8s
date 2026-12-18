FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
COPY knowledge ./knowledge
COPY data ./data
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["python", "/app/server.py"]
