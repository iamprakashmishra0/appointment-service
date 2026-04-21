FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY HMS_Dataset.zip .
CMD ["uvicorn", "app.appointment_service:app", "--host", "0.0.0.0", "--port", "8003"]