FROM python:3.12-slim
WORKDIR /app
COPY get_control/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY get_control /app/get_control
COPY s3_datasets.py /app/s3_datasets.py
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "get_control.server", "--host", "0.0.0.0", "--port", "3510", "--data-dir", "/data/datasets", "--init"]
